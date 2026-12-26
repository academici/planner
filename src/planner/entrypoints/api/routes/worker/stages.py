"""Stage start, stage result recording, and assignment release HTTP handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api._request import read_json_body
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.live_attempts import get_attempt_live_broker
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PreconditionFailed, ValidationFailed
from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.access.public import (
    TokenSecret,
    revoke_assignment_tokens,
)
from planner.modules.execution.public import (
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    AttemptState,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    ReviewVerdict,
    RunRepository,
    RunTaskRepository,
    StageState,
    advance_task,
    begin_stage,
    complete_run_if_terminal,
    record_review_verdict,
    record_stage_result,
    recover_interrupted_task,
    thaw_json,
)

from ._shared import (
    AGENT_STAGE_TYPES,
    OUTCOME_KIND_TO_STAGE_STATE,
    check_claim_binding,
    check_worker_uow_access,
    decision_to_instruction,
    extract_claim,
    find_workflow_stage,
    idempotency_lookup,
    idempotency_store,
    int_field,
    parse_runtime_token_secret,
    parse_uuid,
    worker_request_digest,
)
from .checks_review import resolve_run_checks_metadata
from .claim_heartbeat import refresh_decision_after_heartbeat_if_needed
from .context import prepare_agent_stage_step
from .sealing_proofs import (
    extract_sealed_outputs,
    extract_stage_output_refs,
    preserve_sealed_outputs,
    validate_stage_proof,
)


async def start_stage(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = await read_json_body(request, allow_empty=True)
    parsed_claim = extract_claim(body, assignment_id)
    stage_id = str(body.get("stage_id", "")).strip()
    if not stage_id:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "stage_id is required", details={"field": "stage_id"}
        )
    raw_stage_type = body.get("stage_type")
    explicit_stage_type = str(raw_stage_type).strip() if isinstance(raw_stage_type, str) else ""
    round_no = int_field(body.get("round_no", 1), "round_no", minimum=1)
    raw_dec = body.get("decision_id")
    decision_id = parse_uuid(raw_dec, "decision_id") if raw_dec is not None else None
    raw_runtime_secret = body.get("runtime_token_secret")
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool, int]:
        now = app.clock.now()
        req_digest = worker_request_digest(
            "execution.begin_stage", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            check_claim_binding(parsed_claim, assignment)

            replayed = idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.begin_stage",
                req_digest=req_digest,
            )
            if replayed is not None:
                status_code = 200 if replayed.get("outcome") == "already_completed" else 201
                return dict(replayed), True, status_code

            bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
            stage_def = find_workflow_stage(bundle.workflow_definition, stage_id)
            resolved_stage_type = explicit_stage_type
            if not resolved_stage_type:
                if stage_def is None or not isinstance(stage_def.get("stage_type"), str):
                    raise PreconditionFailed(
                        ErrorCode.INVALID_TRANSITION,
                        f"stage_id {stage_id!r} not found in workflow definition",
                        details={"stage_id": stage_id},
                    )
                resolved_stage_type = str(stage_def["stage_type"])

            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            run = uow.repo(RunRepository).get(assignment.run_id)
            lease = assign_repo.get_lease(assignment_id)

            # Duplicate BeginStage for an already-completed (attempt, stage_id, round_no) with valid fencing.
            attempt_repo = uow.repo(AttemptRepository)
            attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
            completed_match = next(
                (
                    s
                    for s in reversed(attempt_stages)
                    if s.stage_id == stage_id and s.round_no == round_no and s.state is StageState.SUCCEEDED
                ),
                None,
            )
            if (
                completed_match is not None
                and assignment.state is AssignmentState.ACTIVE
                and assignment.fencing_token == parsed_claim.fencing_token
                and task.fencing_epoch == parsed_claim.fencing_token
                and now < lease.expires_at
                and task.current_attempt_id == assignment.attempt_id
            ):
                decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
                latest_dec = decisions[-1] if decisions else None
                next_inst: JsonObject = (
                    decision_to_instruction(latest_dec, bundle.workflow_definition, task)
                    if latest_dec is not None
                    else {"kind": "release", "release_reason": "completed"}
                )
                prior_outcome: JsonObject = (
                    cast("JsonObject", thaw_json(completed_match.result_payload))
                    if completed_match.result_payload is not None
                    else {}
                )
                already_result: JsonObject = {
                    "outcome": "already_completed",
                    "stage_record_id": str(completed_match.id),
                    "already_completed": True,
                    "prior_outcome": prior_outcome,
                    "prior_outcome_kind": completed_match.outcome_kind,
                    "next": next_inst,
                }
                idempotency_store(
                    uow,
                    workspace_id=assignment.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.begin_stage",
                    req_digest=req_digest,
                    result=already_result,
                    now=now,
                )
                uow.commit()
                return dict(already_result), False, 200

            runtime_secret: TokenSecret | None = None
            if resolved_stage_type in AGENT_STAGE_TYPES:
                runtime_secret = parse_runtime_token_secret(raw_runtime_secret)

            refresh_decision_after_heartbeat_if_needed(
                uow,
                assignment=assignment,
                task=task,
                stage_id=stage_id,
                round_no=round_no,
                decision_id=decision_id,
                app=app,
                now=now,
            )

            stage = begin_stage(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                stage_id=stage_id,
                stage_type=resolved_stage_type,
                round_no=round_no,
                ids=app.ids,
                now=now,
                decision_id=decision_id,
            )
            result: JsonObject = {
                "outcome": "ready",
                "stage_record_id": str(stage.id),
                "already_completed": False,
                "assignment_id": str(assignment_id),
                "attempt_id": str(stage.attempt_id),
                "stage_id": stage.stage_id,
                "stage_type": stage.stage_type,
                "round_no": stage.round_no,
                "state": stage.state.value,
                "fencing_token": stage.fencing_token,
                **(
                    {
                        "checks": cast(
                            "JsonValue",
                            resolve_run_checks_metadata(uow, run=run, task=task, stage=stage),
                        )
                    }
                    if resolved_stage_type == "run_checks"
                    else {}
                ),
                **(
                    {
                        "step": prepare_agent_stage_step(
                            app,
                            uow,
                            basis=basis,
                            run=run,
                            bundle=bundle,
                            task=task,
                            assignment=assignment,
                            lease=lease,
                            stage=stage,
                            stage_def=stage_def,
                            runtime_secret=runtime_secret,
                            now=now,
                        )
                    }
                    if runtime_secret is not None
                    else {}
                ),
            }
            idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.begin_stage",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False, 201

    payload, replayed, status_code = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=status_code, headers=headers)


def _resolve_stage_result_state(body: Mapping[str, Any], outcome_kind: str | None) -> StageState:
    raw_state = body.get("state")
    if raw_state is not None:
        try:
            return StageState(str(raw_state))
        except ValueError:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid stage state {raw_state!r}") from None
    if outcome_kind is not None:
        mapped = OUTCOME_KIND_TO_STAGE_STATE.get(outcome_kind)
        if mapped is not None:
            return mapped
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid outcome_kind {outcome_kind!r}",
            details={"field": "outcome_kind"},
        )
    return StageState.SUCCEEDED


async def stage_result(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
    stage_record_id = parse_uuid(request.path_params.get("stage_record_id"), "stage_record_id")
    body = await read_json_body(request, allow_empty=True)
    parsed_claim = extract_claim(body, assignment_id)
    if "stage_record_id" in body:
        body_stage_id = parse_uuid(body.get("stage_record_id"), "stage_record_id")
        if body_stage_id != stage_record_id:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "Body stage_record_id does not match URL stage_record_id",
                details={"field": "stage_record_id"},
            )
    raw_outcome_kind = body.get("outcome_kind")
    outcome_kind = str(raw_outcome_kind) if isinstance(raw_outcome_kind, str) else None
    stage_state = _resolve_stage_result_state(body, outcome_kind)
    raw_payload: object = body["outcome"] if "outcome" in body else body.get("result_payload")
    if raw_payload is not None and not isinstance(raw_payload, Mapping):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "outcome / result_payload must be a JSON object")
    result_payload: dict[str, Any] | None = (
        dict(cast("Mapping[str, Any]", raw_payload)) if isinstance(raw_payload, Mapping) else None
    )
    output_digest, raw_output_id = extract_stage_output_refs(body, result_payload)
    error_code = cast("str | None", body.get("error_code"))
    if error_code is None and result_payload is not None:
        raw_err = result_payload.get("error_code")
        if isinstance(raw_err, str) and raw_err:
            error_code = raw_err
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = worker_request_digest(
            "execution.record_stage_result",
            {"assignment_id": str(assignment_id), "stage_record_id": str(stage_record_id), **body},
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            check_claim_binding(parsed_claim, assignment)

            replayed = idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.record_stage_result",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            attempt_repo = uow.repo(AttemptRepository)
            attempt = attempt_repo.get(assignment.attempt_id)
            prior_sealed = extract_sealed_outputs(attempt)
            stage = attempt_repo.get_stage(stage_record_id)
            if (
                stage.attempt_id != assignment.attempt_id
                or stage.run_id != assignment.run_id
                or stage.task_id != assignment.task_id
                or stage.fencing_token != parsed_claim.fencing_token
            ):
                raise Conflict(
                    ErrorCode.LEASE_LOST,
                    "stage_record_id does not belong to the fenced assignment",
                    details={"stage_record_id": str(stage_record_id)},
                )
            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            run = uow.repo(RunRepository).get(assignment.run_id)
            stage_payload, resolved_output_digest, blockers = validate_stage_proof(
                uow,
                stage=stage,
                state=stage_state,
                task=task,
                attempt=attempt,
                payload=result_payload,
                output_digest=output_digest,
                output_id=raw_output_id,
                outcome_kind=outcome_kind,
            )
            updated = record_stage_result(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                stage_id=str(body.get("stage_id", stage.stage_id)),
                stage_execution_id=stage_record_id,
                state=stage_state,
                result_payload=stage_payload,
                output_digest=resolved_output_digest,
                error_code=error_code,
                outcome_kind=outcome_kind,
                complete_assignment=bool(body.get("complete_assignment", False)),
                now=now,
                ids=app.ids,
            )
            if (
                blockers is not None
                and stage_payload is not None
                and updated.outcome_kind in {"verdict_green", "verdict_red", "verdict_attention"}
            ):
                record_review_verdict(
                    uow,
                    run_id=run.id,
                    task_id=task.id,
                    profile=task.review_profile or task.profile,
                    verdict=ReviewVerdict(stage_payload["verdict"]),
                    tree_digest=str(resolved_output_digest),
                    open_blockers=blockers,
                    summary=str(stage_payload.get("residual_risk") or stage_payload["verdict"]),
                    ids=app.ids,
                    now=now,
                )
            if prior_sealed:
                preserve_sealed_outputs(attempt_repo, assignment.attempt_id, prior_sealed)
            decision, decision_record, advanced_task = advance_task(
                uow,
                run_id=assignment.run_id,
                task_id=assignment.task_id,
                ids=app.ids,
                now=now,
            )
            complete_run_if_terminal(
                uow,
                run_id=assignment.run_id,
                actor_id=basis.actor.principal_id,
                ids=app.ids,
                now=now,
            )
            bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
            next_instruction = decision_to_instruction(decision, bundle.workflow_definition, advanced_task)
            result: JsonObject = {
                "task_status": advanced_task.status.value,
                "next": next_instruction,
                "stage_record_id": str(updated.id),
                "state": updated.state.value,
                "outcome_kind": updated.outcome_kind,
                "fencing_token": updated.fencing_token,
                "decision_id": str(decision_record.id),
            }
            idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.record_stage_result",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            if decision.action in {"accept", "done", "fail", "rework", "new_attempt"}:
                get_attempt_live_broker(app).mark_ended(assignment.attempt_id)
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


async def release_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = await read_json_body(request, allow_empty=True)
    parsed_claim = extract_claim(body, assignment_id)
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = worker_request_digest(
            "execution.release_assignment", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            check_claim_binding(parsed_claim, assignment)

            replayed = idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.release_assignment",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            task_repo = uow.repo(RunTaskRepository)
            task = task_repo.get(assignment.task_id)

            # Idempotent ack when advance_task already completed the assignment cleanly on this epoch.
            if (
                assignment.state is AssignmentState.COMPLETED
                and assignment.fencing_token == parsed_claim.fencing_token
                and task.fencing_epoch == parsed_claim.fencing_token
            ):
                result: JsonObject = {
                    "assignment_id": str(assignment.id),
                    "state": assignment.state.value,
                    "task_status": task.status.value,
                    "fencing_epoch": task.fencing_epoch,
                }
                idempotency_store(
                    uow,
                    workspace_id=assignment.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.release_assignment",
                    req_digest=req_digest,
                    result=result,
                    now=now,
                )
                uow.commit()
                return dict(result), False

            lease = assign_repo.get_lease(assignment_id)
            if (
                assignment.state is not AssignmentState.ACTIVE
                or assignment.fencing_token != parsed_claim.fencing_token
                or task.fencing_epoch != parsed_claim.fencing_token
                or now >= lease.expires_at
                or task.current_attempt_id != assignment.attempt_id
            ):
                raise Conflict(ErrorCode.LEASE_LOST, "Stale fencing_token or inactive assignment")

            attempt_repo = uow.repo(AttemptRepository)
            attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
            if any(stage.state is StageState.RUNNING for stage in attempt_stages):
                raise PreconditionFailed(
                    ErrorCode.INVALID_TRANSITION,
                    "Cannot release assignment while a stage is actively running",
                    details={"assignment_id": str(assignment_id)},
                )

            released = replace(
                assignment,
                state=AssignmentState.RELEASED,
                finished_at=now,
                row_version=assignment.row_version + 1,
            )
            assign_repo.save(released, expected_version=assignment.row_version)
            revoke_assignment_tokens(uow, assignment_id=assignment.id, by=basis.actor.principal_id, now=now)

            recovered, _ = recover_interrupted_task(uow, assignment, now=now, stopped=AttemptState.CANCELLED)
            next_task_status = recovered.status
            next_epoch = recovered.fencing_epoch

            result = {
                "assignment_id": str(released.id),
                "state": released.state.value,
                "task_status": next_task_status.value,
                "fencing_epoch": next_epoch,
            }
            idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.release_assignment",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            get_attempt_live_broker(app).mark_ended(assignment.attempt_id)
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)
