"""Worker claim, lease heartbeat, stage execution, release, and context finalization routes.

Every route in this module enforces ``require_worker_token`` so assignment-scoped tokens
can never invoke worker claim/heartbeat/lifecycle endpoints (HTTP 403 FORBIDDEN).

Request/response payloads align with ``orch-worker`` wire DTOs
(``crates/orch-worker/src/protocol.rs``) while remaining compatible with explicit
``run_id`` / flat ``fencing_token`` callers.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from planner.application_bus.client import EmbeddedClient
from planner.application_bus.context import AuthBasis
from planner.application_bus.ports import IdempotencyReceipt, IdempotencyStore
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, PreconditionFailed, ValidationFailed
from planner.kernel.ids import (
    ContextManifestId,
    FileVersionId,
    HostId,
    RunId,
    ScopeId,
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWork
from planner.modules.access.public import RbacAuthorizer, effective_permissions, worker_credential_current
from planner.modules.context.public import (
    PhaseBSubmission,
    canonical_json_digest,
    finalize_context_manifest,
    get_context_manifest,
)
from planner.modules.execution.public import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_TASK_STATUSES,
    AdvanceDecision,
    Assignment,
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    AttemptState,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    InboxRepository,
    Run,
    RunRepository,
    RunStatus,
    RunTask,
    RunTaskRepository,
    StageState,
    TaskStatus,
    advance_task,
    begin_stage,
    claim_assignment,
    finalize_stage_context,
    heartbeat_assignment,
    record_stage_result,
    schedule_ready_tasks,
)
from planner.modules.workspace import public as workspace

__all__ = ["build_worker_routes"]

_IDEMPOTENCY_TTL = timedelta(hours=24)

_OUTCOME_KIND_TO_STAGE_STATE: Mapping[str, StageState] = {
    "success": StageState.SUCCEEDED,
    "accepted": StageState.SUCCEEDED,
    "verdict_green": StageState.SUCCEEDED,
    "verdict_attention": StageState.SUCCEEDED,
    "verdict_red": StageState.SUCCEEDED,
    "manual_pending": StageState.SUCCEEDED,
    "cancelled": StageState.CANCELLED,
    "runtime_error": StageState.FAILED,
    "checks_failed": StageState.FAILED,
    "checks_error": StageState.FAILED,
    "checks_unknown": StageState.FAILED,
    "not_acceptable": StageState.FAILED,
    "result_invalid": StageState.FAILED,
    "outcome_unknown": StageState.FAILED,
    "tree_changed": StageState.FAILED,
}

_V1_HOST_STATUS: Mapping[str, str] = {
    "included": "ok",
    "ok": "ok",
    "missing": "missing",
    "unreadable": "unreadable",
    "too_large": "too_large",
    "denied": "denied",
    "skipped_duplicate": "skipped_duplicate",
}


@dataclass(frozen=True, slots=True)
class _ParsedClaim:
    fencing_token: int
    attempt_id: UUID | None = None
    worker_id: UUID | None = None


def _json_body(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid JSON body") from None
    if not isinstance(parsed, dict):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Request body must be a JSON object")
    return cast("dict[str, Any]", parsed)


def _uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID string", details={"field": field}
        )
    try:
        return UUID(value)
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID", details={"field": field}
        ) from None


def _int_field(value: object, field: str, *, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{field} must be an integer >= {minimum}",
            details={"field": field},
        )
    return value


def _extract_claim(body: Mapping[str, Any], assignment_id: UUID) -> _ParsedClaim:
    raw_claim = body.get("claim")
    if isinstance(raw_claim, Mapping):
        claim = cast("Mapping[str, Any]", raw_claim)
        claim_assign = _uuid(claim.get("assignment_id"), "claim.assignment_id")
        if claim_assign != assignment_id:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "claim.assignment_id does not match URL assignment_id",
                details={"field": "claim.assignment_id"},
            )
        attempt_id = _uuid(claim.get("attempt_id"), "claim.attempt_id")
        worker_id = _uuid(claim.get("worker_id"), "claim.worker_id")
        fencing = _int_field(claim.get("fencing_token"), "claim.fencing_token")
        return _ParsedClaim(fencing_token=fencing, attempt_id=attempt_id, worker_id=worker_id)
    if raw_claim is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "claim must be a JSON object",
            details={"field": "claim"},
        )
    fencing = _int_field(body.get("fencing_token"), "fencing_token")
    return _ParsedClaim(fencing_token=fencing)


def _check_claim_binding(parsed: _ParsedClaim, assignment: Assignment) -> None:
    if parsed.worker_id is not None and parsed.worker_id != assignment.worker_id:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "claim.worker_id does not match assignment worker_id",
            details={"assignment_id": str(assignment.id)},
        )
    if parsed.attempt_id is not None and parsed.attempt_id != assignment.attempt_id:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "claim.attempt_id does not match assignment attempt_id",
            details={"assignment_id": str(assignment.id)},
        )


def _check_worker_uow_access(
    app: App,
    uow: UnitOfWork,
    basis: AuthBasis,
    *,
    workspace_id: UUID,
    worker_id: UUID,
) -> None:
    RbacAuthorizer(app.clock).admit_basis(uow, basis)
    grant = basis.actor.grant
    if grant is None or grant.kind != "worker":
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker token required")
    if grant.worker_id is not None and grant.worker_id != worker_id:
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker token is bound to a different worker")
    if not worker_credential_current(uow, grant.token_id, worker_id, now=app.clock.now()):
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker credential is not current for this worker")
    if "worker.claim" not in effective_permissions(uow, basis.actor, ScopeId(workspace_id)):
        raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires worker.claim")


def _worker_request_digest(operation: str, payload: Mapping[str, Any]) -> str:
    return canonical_json_digest({"operation": operation, "dto": dict(payload)})


def _idempotency_lookup(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
) -> JsonObject | None:
    if meta.idempotency_key is None:
        return None
    receipt = uow.repo(IdempotencyStore).get(
        workspace_id, basis.actor.principal_id, operation, meta.idempotency_key
    )
    if receipt is None:
        return None
    if receipt.request_digest != req_digest:
        raise Conflict(
            ErrorCode.IDEMPOTENCY_KEY_REUSED,
            "Idempotency-Key reused with a different request payload",
            details={"operation": operation},
        )
    return dict(receipt.result)


def _idempotency_store(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
    result: JsonObject,
    now: datetime,
) -> None:
    if meta.idempotency_key is None:
        return
    uow.repo(IdempotencyStore).put(
        IdempotencyReceipt(
            workspace_id=workspace_id,
            principal_id=basis.actor.principal_id,
            operation=operation,
            key=meta.idempotency_key,
            request_digest=req_digest,
            result=result,
            created_at=now,
            expires_at=now + _IDEMPOTENCY_TTL,
        )
    )


def _find_workflow_stage(workflow: Mapping[str, Any], stage_id: str) -> Mapping[str, Any] | None:
    raw_stages = workflow.get("stages", ())
    if not isinstance(raw_stages, Sequence):
        return None
    for item in cast("Sequence[object]", raw_stages):
        if isinstance(item, Mapping):
            stage_map = cast("Mapping[str, Any]", item)
            if stage_map.get("id") == stage_id:
                return stage_map
    return None


def _decision_to_instruction(
    decision: AdvanceDecision,
    workflow: Mapping[str, Any],
    task: RunTask,
) -> dict[str, Any]:
    if decision.action == "run_stage" and decision.stage_id is not None:
        stage_def = _find_workflow_stage(workflow, decision.stage_id) or {}
        stage_type = stage_def.get("stage_type")
        round_no = decision.round_no if decision.round_no is not None else 1
        params = stage_def.get("params")
        return {
            "kind": "run_stage",
            "stage_id": decision.stage_id,
            "stage_type": str(stage_type) if isinstance(stage_type, str) else None,
            "mode": "retry" if round_no > 1 else "normal",
            "round_no": round_no,
            "params": dict(cast("Mapping[str, Any]", params)) if isinstance(params, Mapping) else {},
            "input_digest": task.task_digest,
        }
    if decision.action in {"wait", "await_decision", "block"}:
        return {
            "kind": "wait",
            "release_reason": decision.blocking_code or decision.action,
        }
    return {
        "kind": "release",
        "release_reason": decision.action,
    }


def _task_wire_summary(task: RunTask) -> dict[str, Any]:
    scope = (
        None
        if task.declared_write_scope is None
        else [{"mount": r["mount"], "pattern": r["pattern"]} for r in task.declared_write_scope]
    )
    return {
        "id": str(task.id),
        "task_id": str(task.id),
        "run_id": str(task.run_id),
        "workspace_id": str(task.workspace_id),
        "display_key": task.display_key,
        "kind": task.kind.value,
        "status": task.status.value,
        "work_kind": task.work_kind,
        "profile": task.profile,
        "review_mode": task.review_mode,
        "review_profile": task.review_profile,
        "declared_write_scope": scope,
        "checks": list(task.checks),
        "task_digest": task.task_digest,
        "attempt_count": task.attempt_count,
        "fencing_epoch": task.fencing_epoch,
        "row_version": task.row_version,
    }


def _select_candidate_work(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    explicit_run: Run | None,
    explicit_task_id: TaskId | None,
    now: datetime,
) -> tuple[Run, TaskId] | None:
    if explicit_run is not None:
        if explicit_task_id is not None:
            return explicit_run, explicit_task_id
        ready = schedule_ready_tasks(uow, run_id=explicit_run.id, limit=1, now=now)
        return (explicit_run, ready[0]) if ready else None

    active_runs = [
        run
        for run in uow.repo(RunRepository).list_active(limit=200)
        if run.workspace_id == workspace_id
        and run.status is RunStatus.RUNNING
        and not run.emergency_stopped
        and (run.deadline_at is None or now < run.deadline_at)
    ]
    active_runs.sort(key=lambda r: (r.created_at, str(r.id)))
    for candidate_run in active_runs:
        ready = schedule_ready_tasks(uow, run_id=candidate_run.id, limit=1, now=now)
        if ready:
            return candidate_run, ready[0]
    return None


def _compute_finalization_digest_from_request(
    *,
    manifest_id: str,
    estimator_id: str,
    draft_digest: str,
    host_meta: Sequence[Mapping[str, Any]],
    selection: Mapping[str, Any],
    rendered_prompt_digest: str,
) -> str:
    host_blocks: list[dict[str, Any]] = []
    for hm in host_meta:
        raw_status = str(hm.get("status", "missing"))
        host_blocks.append(
            {
                "request_id": str(hm.get("request_id", "")),
                "status": _V1_HOST_STATUS.get(raw_status, raw_status),
                "resolved_path": hm.get("resolved_path"),
                "text_digest": hm.get("text_digest"),
                "size_bytes": hm.get("size_bytes"),
                "tokens_estimate": hm.get("tokens_estimate"),
            }
        )
    raw_included = selection.get("included", [])
    included_refs: list[str] = []
    if isinstance(raw_included, Sequence) and not isinstance(raw_included, (str, bytes)):
        for entry in cast("Sequence[object]", raw_included):
            if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
                seq_entry = cast("Sequence[object]", entry)
                if len(seq_entry) >= 1:
                    included_refs.append(str(seq_entry[0]))
            elif isinstance(entry, str):
                included_refs.append(entry)
    raw_excluded = selection.get("excluded", [])
    excluded: list[dict[str, Any]] = []
    if isinstance(raw_excluded, Sequence) and not isinstance(raw_excluded, (str, bytes)):
        for entry in cast("Sequence[object]", raw_excluded):
            if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
                seq_entry = cast("Sequence[object]", entry)
                if len(seq_entry) >= 2:
                    excluded.append({"source_ref": str(seq_entry[0]), "reason": str(seq_entry[1])})
            elif isinstance(entry, Mapping):
                m = cast("Mapping[str, Any]", entry)
                excluded.append(
                    {"source_ref": str(m.get("source_ref", "")), "reason": str(m.get("reason", ""))}
                )
    digest_payload: dict[str, Any] = {
        "schema_version": "v1",
        "kind": "context_finalization",
        "manifest_id": manifest_id,
        "estimator_id": estimator_id,
        "draft_digest": draft_digest,
        "host_blocks": host_blocks,
        "included_refs": included_refs,
        "excluded": excluded,
        "total_tokens_estimate": int(selection.get("total_tokens", 0)),
        "prompt_digest": rendered_prompt_digest,
    }
    return canonical_json_digest(digest_payload)


def _strip_host_block_text(rows: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    cleaned: list[dict[str, Any]] = []
    for row in rows:
        item = {
            "request_id": row.get("request_id"),
            "status": row.get("status"),
            "resolved_path": row.get("resolved_path"),
            "text_digest": row.get("text_digest"),
            "size_bytes": row.get("size_bytes"),
            "tokens_estimate": row.get("tokens_estimate"),
            "research_query_ids": list(cast("Sequence[Any]", row.get("research_query_ids") or ())),
        }
        cleaned.append(item)
    return tuple(cleaned)


async def _worker_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    body = _json_body(await request.body())
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        cmd = workspace.RecordWorkerHeartbeat.from_json(body)
        client = app.client(actor=basis.actor, surface=Surface.API)
        if isinstance(client, EmbeddedClient):
            client = client.for_request(meta, auth_basis=basis)
        res = cast("Any", client.dispatch(cmd))
        return cast("dict[str, Any]", res.to_json())

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _claim_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    body = _json_body(await request.body())
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        worker_id = WorkerId(_uuid(body.get("worker_id"), "worker_id"))
        host_id = HostId(_uuid(body.get("host_id"), "host_id"))
        raw_workspace = body.get("workspace_id")
        raw_run = body.get("run_id")
        if raw_workspace is None and raw_run is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "workspace_id or run_id must be a UUID string",
                details={"field": "workspace_id"},
            )
        explicit_workspace_id = (
            WorkspaceId(_uuid(raw_workspace, "workspace_id")) if raw_workspace is not None else None
        )
        explicit_run_id = RunId(_uuid(raw_run, "run_id")) if raw_run is not None else None
        raw_task = body.get("task_id")
        explicit_task_id = TaskId(_uuid(raw_task, "task_id")) if raw_task is not None else None
        if explicit_task_id is not None and explicit_run_id is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "run_id is required when task_id is explicitly specified",
                details={"field": "run_id"},
            )
        raw_ttl = body.get("lease_ttl_seconds", 300)
        ttl = _int_field(raw_ttl, "lease_ttl_seconds", minimum=1)
        now = app.clock.now()

        req_digest = _worker_request_digest("execution.claim_assignment", body)

        with app.uow_factory(meta, readonly=False) as uow:
            explicit_run: Run | None = None
            if explicit_run_id is not None:
                explicit_run = uow.repo(RunRepository).get(explicit_run_id)
                if explicit_workspace_id is not None and explicit_run.workspace_id != explicit_workspace_id:
                    raise ValidationFailed(
                        ErrorCode.INVALID_REFERENCE,
                        "run_id does not belong to workspace_id",
                        details={"field": "run_id"},
                    )
                workspace_id = explicit_run.workspace_id
            else:
                assert explicit_workspace_id is not None  # noqa: S101
                workspace_id = explicit_workspace_id

            _check_worker_uow_access(app, uow, basis, workspace_id=workspace_id, worker_id=worker_id)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.claim_assignment",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            candidate = _select_candidate_work(
                uow,
                workspace_id=workspace_id,
                explicit_run=explicit_run,
                explicit_task_id=explicit_task_id,
                now=now,
            )
            if candidate is None:
                return {"outcome": "nothing_to_claim"}, False

            chosen_run, chosen_task_id = candidate
            assignment, lease, attempt, claimed_task = claim_assignment(
                uow,
                run_id=chosen_run.id,
                task_id=chosen_task_id,
                worker_id=worker_id,
                host_id=host_id,
                ids=app.ids,
                now=now,
                lease_ttl_seconds=ttl,
            )
            decision, decision_record, advanced_task = advance_task(
                uow,
                run_id=chosen_run.id,
                task_id=claimed_task.id,
                ids=app.ids,
                now=now,
            )
            bundle = uow.repo(ExecutionBundleRepository).get(chosen_run.id)
            instruction = _decision_to_instruction(decision, bundle.workflow_definition, advanced_task)
            renew_every = max(1, ttl // 3)
            result: JsonObject = {
                "assignment_id": str(assignment.id),
                "attempt_id": str(attempt.id),
                "task_id": str(advanced_task.id),
                "run_id": str(assignment.run_id),
                "worker_id": str(assignment.worker_id),
                "host_id": str(assignment.host_id),
                "fencing_token": assignment.fencing_token,
                "lease_expires_at": lease.expires_at.isoformat(),
                "lease_ttl_seconds": ttl,
                "renew_every_seconds": renew_every,
                "state": assignment.state.value,
                "decision_id": str(decision_record.id),
                "instruction": instruction,
                "task": _task_wire_summary(advanced_task),
                "reaped": [],
            }
            _idempotency_store(
                uow,
                workspace_id=workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.claim_assignment",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


async def _assignment_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    ttl = _int_field(body.get("lease_ttl_seconds", 300), "lease_ttl_seconds", minimum=1)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)
            lease = heartbeat_assignment(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                now=app.clock.now(),
                lease_ttl_seconds=ttl,
            )
            run = uow.repo(RunRepository).get(assignment.run_id)
            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            cancel_requested = (
                run.emergency_stopped
                or run.status not in ACTIVE_RUN_STATUSES
                or task.status is TaskStatus.CANCELLED
            )
            uow.commit()
            return {
                "lease_expires_at": lease.expires_at.isoformat(),
                "cancel_requested": cancel_requested,
                "snapshot_requested": False,
                "refusal": None,
                "next": None,
                "assignment_id": str(lease.assignment_id),
                "fencing_token": lease.fencing_token,
                "heartbeat_at": lease.heartbeat_at.isoformat(),
                "expires_at": lease.expires_at.isoformat(),
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


def _refresh_decision_after_heartbeat_if_needed(
    uow: UnitOfWork,
    *,
    assignment: Assignment,
    task: RunTask,
    stage_id: str,
    round_no: int,
    decision_id: UUID | None,
    app: App,
    now: datetime,
) -> None:
    """Re-run authoritative ``advance_task`` if a heartbeat bumped ``task.row_version`` before stage start."""
    if decision_id is not None:
        return
    if task.status not in {TaskStatus.ASSIGNED, TaskStatus.EXECUTING}:
        return
    open_inbox = [
        req for req in uow.repo(InboxRepository).list_open_for_run(task.run_id) if req.task_id == task.id
    ]
    if open_inbox:
        return
    attempt_repo = uow.repo(AttemptRepository)
    attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
    if any(s.state is StageState.RUNNING for s in attempt_stages):
        return

    decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
    if not decisions:
        advance_task(uow, run_id=assignment.run_id, task_id=task.id, ids=app.ids, now=now)
        return

    latest = decisions[-1]
    expected_post = (
        latest.resulting_state_version
        if latest.resulting_state_version is not None
        else latest.expected_state_version + 1
    )
    if (
        latest.attempt_id == assignment.attempt_id
        and latest.action == "run_stage"
        and latest.stage_id == stage_id
        and (latest.round_no if latest.round_no is not None else 1) == round_no
        and task.row_version != expected_post
        and not any(s.decision_id == latest.id for s in attempt_repo.list_stages_for_task(task.id))
        and not any(s.finished_at is not None and s.finished_at > latest.decided_at for s in attempt_stages)
    ):
        advance_task(uow, run_id=assignment.run_id, task_id=task.id, ids=app.ids, now=now)


async def _start_stage(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    stage_id = str(body.get("stage_id", "")).strip()
    if not stage_id:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "stage_id is required", details={"field": "stage_id"}
        )
    raw_stage_type = body.get("stage_type")
    explicit_stage_type = str(raw_stage_type).strip() if isinstance(raw_stage_type, str) else ""
    round_no = _int_field(body.get("round_no", 1), "round_no", minimum=1)
    raw_dec = body.get("decision_id")
    decision_id = _uuid(raw_dec, "decision_id") if raw_dec is not None else None
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.begin_stage", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.begin_stage",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
            stage_def = _find_workflow_stage(bundle.workflow_definition, stage_id)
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
            _refresh_decision_after_heartbeat_if_needed(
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
                "outcome": "started",
                "stage_record_id": str(stage.id),
                "already_completed": False,
                "assignment_id": str(assignment_id),
                "attempt_id": str(stage.attempt_id),
                "stage_id": stage.stage_id,
                "stage_type": stage.stage_type,
                "round_no": stage.round_no,
                "state": stage.state.value,
                "fencing_token": stage.fencing_token,
            }
            _idempotency_store(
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
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=201, headers=headers)


def _resolve_stage_result_state(body: Mapping[str, Any], outcome_kind: str | None) -> StageState:
    raw_state = body.get("state")
    if raw_state is not None:
        try:
            return StageState(str(raw_state))
        except ValueError:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid stage state {raw_state!r}") from None
    if outcome_kind is not None:
        mapped = _OUTCOME_KIND_TO_STAGE_STATE.get(outcome_kind)
        if mapped is not None:
            return mapped
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid outcome_kind {outcome_kind!r}",
            details={"field": "outcome_kind"},
        )
    return StageState.SUCCEEDED


async def _stage_result(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    stage_record_id = _uuid(request.path_params.get("stage_record_id"), "stage_record_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    if "stage_record_id" in body:
        body_stage_id = _uuid(body.get("stage_record_id"), "stage_record_id")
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
    output_digest = cast("str | None", body.get("output_digest"))
    if output_digest is None and result_payload is not None:
        raw_out_id = result_payload.get("output_digest")
        if isinstance(raw_out_id, str) and raw_out_id:
            output_digest = raw_out_id
    error_code = cast("str | None", body.get("error_code"))
    if error_code is None and result_payload is not None:
        raw_err = result_payload.get("error_code")
        if isinstance(raw_err, str) and raw_err:
            error_code = raw_err
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.record_stage_result",
            {"assignment_id": str(assignment_id), "stage_record_id": str(stage_record_id), **body},
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.record_stage_result",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            stage = uow.repo(AttemptRepository).get_stage(stage_record_id)
            updated = record_stage_result(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                stage_id=str(body.get("stage_id", stage.stage_id)),
                stage_execution_id=stage_record_id,
                state=stage_state,
                result_payload=result_payload,
                output_digest=output_digest,
                error_code=error_code,
                outcome_kind=outcome_kind,
                complete_assignment=bool(body.get("complete_assignment", False)),
                now=now,
                ids=app.ids,
            )
            decision, decision_record, advanced_task = advance_task(
                uow,
                run_id=assignment.run_id,
                task_id=assignment.task_id,
                ids=app.ids,
                now=now,
            )
            bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
            next_instruction = _decision_to_instruction(decision, bundle.workflow_definition, advanced_task)
            result: JsonObject = {
                "task_status": advanced_task.status.value,
                "next": next_instruction,
                "stage_record_id": str(updated.id),
                "state": updated.state.value,
                "outcome_kind": updated.outcome_kind,
                "fencing_token": updated.fencing_token,
                "decision_id": str(decision_record.id),
            }
            _idempotency_store(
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
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


async def _release_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.release_assignment", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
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
                _idempotency_store(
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

            attempt = attempt_repo.get(assignment.attempt_id)
            if attempt.state is AttemptState.RUNNING:
                attempt_repo.save(replace(attempt, state=AttemptState.CANCELLED, finished_at=now))

            next_task_status = task.status
            next_epoch = task.fencing_epoch
            if task.status not in TERMINAL_TASK_STATUSES:
                next_task_status = TaskStatus.READY
                next_epoch = task.fencing_epoch + 1
                updated_task = replace(
                    task,
                    status=next_task_status,
                    current_attempt_id=None,
                    output_digest=(
                        task.output_digest if task.carried_forward_from_task_id is not None else None
                    ),
                    fencing_epoch=next_epoch,
                    last_activity_at=now,
                    row_version=task.row_version + 1,
                )
                task_repo.save(updated_task, expected_version=task.row_version)

            result = {
                "assignment_id": str(released.id),
                "state": released.state.value,
                "task_status": next_task_status.value,
                "fencing_epoch": next_epoch,
            }
            _idempotency_store(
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

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


async def _finalize_manifest(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    meta = request_meta(request)
    if meta.idempotency_key is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Idempotency-Key is forbidden on finalize-manifest",
            details={"field": "Idempotency-Key", "reason": "not_idempotent"},
        )
    manifest_id = ContextManifestId(_uuid(request.path_params.get("manifest_id"), "manifest_id"))
    body = _json_body(await request.body())

    def _run() -> dict[str, Any]:
        if "manifest_id" in body:
            body_mid = _uuid(body.get("manifest_id"), "manifest_id")
            if body_mid != manifest_id:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "Body manifest_id does not match URL manifest_id",
                    details={"field": "manifest_id"},
                )
        raw_host_rows = body["host_meta"] if "host_meta" in body else body.get("host_blocks", [])
        if not isinstance(raw_host_rows, list):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "host_meta / host_blocks must be an array")
        host_meta = (
            tuple(cast("list[dict[str, Any]]", raw_host_rows))
            if "host_meta" in body
            else _strip_host_block_text(cast("list[dict[str, Any]]", raw_host_rows))
        )
        raw_facts = body["facts_meta"] if "facts_meta" in body else body.get("host_facts", {})
        raw_selection = (
            body["claimed_selection"] if "claimed_selection" in body else body.get("selection", {})
        )
        if not isinstance(raw_facts, Mapping) or not isinstance(raw_selection, Mapping):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "facts_meta/host_facts and claimed_selection/selection must be objects",
            )
        prompt_blob = body.get("prompt_staged_blob")
        prompt_blob_map = cast("Mapping[str, Any]", prompt_blob) if isinstance(prompt_blob, Mapping) else None
        rendered_prompt_digest = str(body.get("rendered_prompt_digest", ""))
        artifact_prompt_digest = str(
            body.get("artifact_prompt_digest")
            or (prompt_blob_map.get("digest", "") if prompt_blob_map is not None else "")
            or rendered_prompt_digest
        )
        raw_pfv = body.get("prompt_file_version_id") or (
            prompt_blob_map.get("staged_blob_id") if prompt_blob_map is not None else None
        )
        prompt_file_version_id = FileVersionId(_uuid(raw_pfv, "prompt_file_version_id"))
        draft_digest = str(body.get("draft_digest", ""))
        estimator_id = str(body.get("estimator_id", ""))
        expected_fin = body.get("expected_finalization_digest")
        if isinstance(expected_fin, str) and expected_fin:
            expected_finalization_digest = expected_fin
        else:
            expected_finalization_digest = _compute_finalization_digest_from_request(
                manifest_id=str(manifest_id),
                estimator_id=estimator_id,
                draft_digest=draft_digest,
                host_meta=host_meta,
                selection=cast("Mapping[str, Any]", raw_selection),
                rendered_prompt_digest=rendered_prompt_digest,
            )

        submission = PhaseBSubmission(
            manifest_id=manifest_id,
            draft_digest=draft_digest,
            estimator_id=estimator_id,
            host_meta=host_meta,
            facts_meta=dict(cast("Mapping[str, Any]", raw_facts)),
            claimed_selection=dict(cast("Mapping[str, Any]", raw_selection)),
            rendered_prompt_digest=rendered_prompt_digest,
            artifact_prompt_digest=artifact_prompt_digest,
            prompt_file_version_id=prompt_file_version_id,
            finalized_at=str(body.get("finalized_at", app.clock.now().isoformat())),
            expected_finalization_digest=expected_finalization_digest,
            store_host_content=bool(body.get("store_host_content", False)),
            runtime_self_loaded=tuple(cast("list[dict[str, Any]]", body.get("runtime_self_loaded", []))),
        )
        raw_claim = body.get("claim")
        now = app.clock.now()
        with app.uow_factory(meta, readonly=False) as uow:
            if isinstance(raw_claim, Mapping):
                claim_map = cast("Mapping[str, Any]", raw_claim)
                claim_assign_id = _uuid(claim_map.get("assignment_id"), "claim.assignment_id")
                parsed_claim = _extract_claim(body, claim_assign_id)
                assignment = uow.repo(AssignmentRepository).get(claim_assign_id)
                _check_worker_uow_access(
                    app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
                )
                _check_claim_binding(parsed_claim, assignment)
                stored, verified = finalize_stage_context(
                    uow,
                    assignment_id=claim_assign_id,
                    fencing_token=parsed_claim.fencing_token,
                    submission=submission,
                    now=now,
                )
            else:
                existing = get_context_manifest(uow, manifest_id)
                grant = basis.actor.grant
                assert grant is not None  # noqa: S101
                assert grant.worker_id is not None  # noqa: S101
                _check_worker_uow_access(
                    app, uow, basis, workspace_id=existing.workspace_id, worker_id=grant.worker_id
                )
                stored, verified = finalize_context_manifest(uow, submission=submission, now=now)
            uow.commit()
            doc = stored.manifest_document
            return {
                "manifest_id": str(stored.id),
                "state": stored.state.value,
                "mode": str(doc.get("mode") or "budgeted"),
                "task_digest": str(doc.get("task_digest") or ""),
                "prompt_digest": str(
                    stored.prompt_digest or doc.get("prompt_digest") or submission.rendered_prompt_digest
                ),
                "total_tokens_estimate": int(doc.get("total_tokens_estimate") or 0),
                "finalization_digest": verified.finalization_digest,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


def build_worker_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct worker claim/heartbeat/stage/release/finalization routes."""

    async def hb(req: Request) -> Response:
        return await _worker_heartbeat(app, req)

    async def claim(req: Request) -> Response:
        return await _claim_assignment(app, req)

    async def assign_hb(req: Request) -> Response:
        return await _assignment_heartbeat(app, req)

    async def start(req: Request) -> Response:
        return await _start_stage(app, req)

    async def result(req: Request) -> Response:
        return await _stage_result(app, req)

    async def release(req: Request) -> Response:
        return await _release_assignment(app, req)

    async def finalize(req: Request) -> Response:
        return await _finalize_manifest(app, req)

    return (
        AsgiRoute("/api/v1/worker/heartbeat", hb, methods=("POST",), name="worker_heartbeat"),
        AsgiRoute(
            "/api/v1/worker/assignments/claim", claim, methods=("POST",), name="worker_claim_assignment"
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/heartbeat",
            assign_hb,
            methods=("POST",),
            name="worker_assignment_heartbeat",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/stages",
            start,
            methods=("POST",),
            name="worker_begin_stage",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
            result,
            methods=("POST",),
            name="worker_record_stage_result",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/release",
            release,
            methods=("POST",),
            name="worker_release_assignment",
        ),
        AsgiRoute(
            "/api/v1/context-manifests/{manifest_id}/finalize",
            finalize,
            methods=("POST",),
            name="worker_finalize_context_manifest",
        ),
    )
