"""Worker heartbeat, assignment claiming, and lease heartbeat HTTP handlers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from planner.application_bus.client import EmbeddedClient
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api._request import read_json_body
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.request_context import request_meta
from planner.entrypoints.api.versioning import check_worker_version
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, NotFound, ValidationFailed
from planner.kernel.ids import (
    HostId,
    RunId,
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import Surface, UnitOfWork
from planner.modules.access.public import (
    extend_assignment_tokens,
)
from planner.modules.execution.public import (
    ACTIVE_RUN_STATUSES,
    Assignment,
    AssignmentRepository,
    AttemptRepository,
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
    heartbeat_assignment,
    schedule_ready_tasks,
)
from planner.modules.execution.public import claim_assignment as _exec_claim_assignment
from planner.modules.workspace import public as workspace

from ._shared import (
    check_claim_binding,
    check_worker_uow_access,
    decision_to_instruction,
    extract_claim,
    idempotency_lookup,
    idempotency_store,
    int_field,
    parse_uuid,
    resolve_max_lease_ttl,
    task_wire_summary,
    worker_request_digest,
)


def _select_candidate_work(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    explicit_run: Run | None,
    host_id: HostId,
    explicit_task_id: TaskId | None,
    now: datetime,
) -> tuple[Run, TaskId] | None:
    if explicit_run is not None:
        if explicit_task_id is not None:
            return explicit_run, explicit_task_id
        ready = schedule_ready_tasks(uow, run_id=explicit_run.id, limit=1, now=now, host_id=host_id)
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
        ready = schedule_ready_tasks(uow, run_id=candidate_run.id, limit=1, now=now, host_id=host_id)
        if ready:
            return candidate_run, ready[0]
    return None


def _normalize_worker_heartbeat_body(body: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(body)
    raw_caps = normalized.get("capabilities")
    if isinstance(raw_caps, Mapping):
        caps = dict(cast("Mapping[str, Any]", raw_caps))
        if "planner_version" not in caps and "skm_version" in caps:
            caps["planner_version"] = caps.pop("skm_version")
        normalized["capabilities"] = caps
    return normalized


async def worker_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    body = await read_json_body(request, allow_empty=True)
    normalized_body = _normalize_worker_heartbeat_body(body)
    try:
        cmd = workspace.RecordWorkerHeartbeat.from_json(normalized_body)
    except ValueError as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, str(exc)) from None
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        client = app.client(actor=basis.actor, surface=Surface.API)
        if isinstance(client, EmbeddedClient):
            client = client.for_request(meta, auth_basis=basis)
        res = cast("Any", client.dispatch(cmd))
        return cast("dict[str, Any]", res.to_json())

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


def _verify_worker_host(uow: UnitOfWork, worker_id: WorkerId, host_id: HostId) -> None:
    try:
        worker_view = workspace.get_worker(uow, worker_id)
    except NotFound:
        return
    if worker_view.host_id != host_id:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "host_id does not match registered worker host_id",
            details={"worker_id": str(worker_id)},
        )


async def claim_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    body = await read_json_body(request, allow_empty=True)
    raw_settings = getattr(request.app.state, "settings", None)
    if isinstance(raw_settings, Mapping):
        settings_map = cast("Mapping[str, Any]", raw_settings)
        raw_min: object = settings_map.get("execution.worker.min_version") or settings_map.get(
            "api.min_client_version"
        )
    else:
        raw_min = None
    minimum = str(raw_min) if raw_min is not None else "0.1.0"
    check_worker_version(body.get("worker_version"), minimum)
    meta = request_meta(request)

    raw_ttl = body.get("lease_ttl_seconds", 300)
    settings_map = cast("Mapping[str, Any]", raw_settings) if isinstance(raw_settings, Mapping) else None
    max_ttl = resolve_max_lease_ttl(settings_map)

    def _run() -> tuple[dict[str, Any], bool]:
        worker_id = WorkerId(parse_uuid(body.get("worker_id"), "worker_id"))
        host_id = HostId(parse_uuid(body.get("host_id"), "host_id"))
        raw_workspace = body.get("workspace_id")
        raw_run = body.get("run_id")
        if raw_workspace is None and raw_run is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "workspace_id or run_id must be a UUID string",
                details={"field": "workspace_id"},
            )
        explicit_workspace_id = (
            WorkspaceId(parse_uuid(raw_workspace, "workspace_id")) if raw_workspace is not None else None
        )
        explicit_run_id = RunId(parse_uuid(raw_run, "run_id")) if raw_run is not None else None
        raw_task = body.get("task_id")
        explicit_task_id = TaskId(parse_uuid(raw_task, "task_id")) if raw_task is not None else None
        if explicit_task_id is not None and explicit_run_id is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "run_id is required when task_id is explicitly specified",
                details={"field": "run_id"},
            )
        ttl = int_field(raw_ttl, "lease_ttl_seconds", minimum=1, maximum=max_ttl)
        now = app.clock.now()

        req_digest = worker_request_digest("execution.claim_assignment", body)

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

            check_worker_uow_access(app, uow, basis, workspace_id=workspace_id, worker_id=worker_id)
            _verify_worker_host(uow, worker_id, host_id)

            replayed = idempotency_lookup(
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
                host_id=host_id,
                explicit_task_id=explicit_task_id,
                now=now,
            )
            if candidate is None:
                return {"outcome": "nothing_to_claim"}, False

            chosen_run, chosen_task_id = candidate
            assignment, lease, attempt, claimed_task = _exec_claim_assignment(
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
            instruction = decision_to_instruction(decision, bundle.workflow_definition, advanced_task)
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
                "task": task_wire_summary(advanced_task),
                "reaped": [],
            }
            idempotency_store(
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


async def assignment_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = await read_json_body(request, allow_empty=True)
    parsed_claim = extract_claim(body, assignment_id)
    raw_settings = getattr(request.app.state, "settings", None)
    max_ttl = resolve_max_lease_ttl(
        cast("Mapping[str, Any]", raw_settings) if isinstance(raw_settings, Mapping) else None
    )
    ttl = int_field(body.get("lease_ttl_seconds", 300), "lease_ttl_seconds", minimum=1, maximum=max_ttl)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            check_claim_binding(parsed_claim, assignment)
            lease = heartbeat_assignment(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                now=app.clock.now(),
                lease_ttl_seconds=ttl,
            )
            extend_assignment_tokens(
                uow,
                assignment_id=assignment_id,
                expires_at=lease.expires_at,
                now=app.clock.now(),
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


def refresh_decision_after_heartbeat_if_needed(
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
