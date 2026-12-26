"""Worker attempt failure reporting HTTP handler."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api._request import read_json_body
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.live_attempts import get_attempt_live_broker
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, ValidationFailed
from planner.kernel.json_types import JsonObject
from planner.modules.access.public import (
    revoke_assignment_tokens,
)
from planner.modules.execution.public import (
    Assignment,
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    AttemptState,
    RunTaskRepository,
    StageState,
    recover_interrupted_task,
)

from ._shared import (
    ParsedClaim,
    check_claim_binding,
    check_worker_uow_access,
    extract_claim,
    idempotency_lookup,
    idempotency_store,
    int_field,
    parse_uuid,
    worker_request_digest,
)


@dataclass(frozen=True, slots=True)
class _ParsedFailureRequest:
    claim: ParsedClaim
    stage_record_id: UUID | None
    error_class: str
    detail: str
    worktree_dirty: bool
    retry_after_seconds: int | None
    usage: object


def _parse_failure_request(body: Mapping[str, Any], assignment_id: UUID) -> _ParsedFailureRequest:
    parsed_claim = extract_claim(body, assignment_id)
    raw_stage_id = body.get("stage_record_id")
    stage_record_id = parse_uuid(raw_stage_id, "stage_record_id") if raw_stage_id is not None else None
    raw_error_class = body.get("error_class")
    if not isinstance(raw_error_class, str) or not raw_error_class.strip():
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "error_class must be a non-empty string",
            details={"field": "error_class"},
        )
    raw_detail = body.get("detail")
    if not isinstance(raw_detail, str):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "detail must be a string",
            details={"field": "detail"},
        )
    worktree_dirty = body.get("worktree_dirty")
    if not isinstance(worktree_dirty, bool):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "worktree_dirty must be a boolean",
            details={"field": "worktree_dirty"},
        )
    raw_retry_after = body.get("retry_after_seconds")
    retry_after = (
        int_field(raw_retry_after, "retry_after_seconds", minimum=0) if raw_retry_after is not None else None
    )
    return _ParsedFailureRequest(
        claim=parsed_claim,
        stage_record_id=stage_record_id,
        error_class=raw_error_class.strip(),
        detail=raw_detail,
        worktree_dirty=worktree_dirty,
        retry_after_seconds=retry_after,
        usage=body.get("usage"),
    )


def _close_running_stages_on_failure(
    attempt_repo: AttemptRepository,
    *,
    assignment: Assignment,
    parsed: _ParsedFailureRequest,
    now: datetime,
) -> None:
    is_shutdown = parsed.error_class == "worker_shutdown"
    terminal_stage_state = StageState.CANCELLED if is_shutdown else StageState.FAILED
    terminal_outcome_kind = "cancelled" if is_shutdown else "runtime_error"
    stage_error_code = parsed.error_class.upper()
    failure_payload: dict[str, Any] = {
        "error_class": parsed.error_class,
        "detail": parsed.detail,
        "worktree_dirty": parsed.worktree_dirty,
    }
    if parsed.retry_after_seconds is not None:
        failure_payload["retry_after_seconds"] = parsed.retry_after_seconds
    if parsed.usage is not None:
        failure_payload["usage"] = parsed.usage

    if parsed.stage_record_id is not None:
        target_stage = attempt_repo.get_stage(parsed.stage_record_id)
        if (
            target_stage.attempt_id != assignment.attempt_id
            or target_stage.fencing_token != parsed.claim.fencing_token
        ):
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "stage_record_id does not belong to the fenced assignment",
                details={"stage_record_id": str(parsed.stage_record_id)},
            )
        if target_stage.state is StageState.RUNNING:
            attempt_repo.save_stage(
                replace(
                    target_stage,
                    state=terminal_stage_state,
                    finished_at=now,
                    result_payload=failure_payload,
                    error_code=stage_error_code,
                    outcome_kind=terminal_outcome_kind,
                )
            )

    for running_stage in attempt_repo.list_stages(assignment.attempt_id):
        if running_stage.state is StageState.RUNNING:
            attempt_repo.save_stage(
                replace(
                    running_stage,
                    state=terminal_stage_state,
                    finished_at=now,
                    result_payload=failure_payload,
                    error_code=stage_error_code,
                    outcome_kind=terminal_outcome_kind,
                )
            )


async def report_attempt_failure(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = await read_json_body(request, allow_empty=True)
    parsed = _parse_failure_request(body, assignment_id)
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = worker_request_digest(
            "execution.report_attempt_failure", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            check_claim_binding(parsed.claim, assignment)

            replayed = idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.report_attempt_failure",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            task_repo = uow.repo(RunTaskRepository)
            task = task_repo.get(assignment.task_id)
            lease = assign_repo.get_lease(assignment_id)
            if (
                assignment.state is not AssignmentState.ACTIVE
                or assignment.fencing_token != parsed.claim.fencing_token
                or task.fencing_epoch != parsed.claim.fencing_token
                or now >= lease.expires_at
                or task.current_attempt_id != assignment.attempt_id
            ):
                raise Conflict(ErrorCode.LEASE_LOST, "Stale fencing_token or inactive assignment")

            attempt_repo = uow.repo(AttemptRepository)
            _close_running_stages_on_failure(attempt_repo, assignment=assignment, parsed=parsed, now=now)

            released = replace(
                assignment,
                state=AssignmentState.RELEASED,
                finished_at=now,
                row_version=assignment.row_version + 1,
            )
            assign_repo.save(released, expected_version=assignment.row_version)
            revoke_assignment_tokens(uow, assignment_id=assignment.id, by=basis.actor.principal_id, now=now)

            recovered, next_attempt_state = recover_interrupted_task(
                uow,
                assignment,
                now=now,
                dirty=parsed.worktree_dirty,
                stopped=AttemptState.CANCELLED
                if parsed.error_class == "worker_shutdown"
                else AttemptState.FAILED,
            )
            next_task_status = recovered.status
            next_epoch = recovered.fencing_epoch

            result: JsonObject = {
                "recorded": True,
                "assignment_id": str(released.id),
                "attempt_id": str(assignment.attempt_id),
                "state": released.state.value,
                "attempt_state": next_attempt_state.value,
                "task_status": next_task_status.value,
                "fencing_epoch": next_epoch,
                "error_class": parsed.error_class,
                "worktree_dirty": parsed.worktree_dirty,
            }
            idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.report_attempt_failure",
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
