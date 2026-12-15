"""Worker claim, lease heartbeat, stage execution, and context finalization routes.

Every route in this module enforces ``require_worker_token`` so assignment-scoped tokens
can never invoke worker claim/heartbeat/lifecycle endpoints (HTTP 403 FORBIDDEN).
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

from planner.application_bus.client import EmbeddedClient
from planner.application_bus.context import AuthBasis
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, ValidationFailed
from planner.kernel.ids import ContextManifestId, FileVersionId, HostId, RunId, ScopeId, TaskId, WorkerId
from planner.kernel.ports_uow import Surface
from planner.modules.access.public import RbacAuthorizer, effective_permissions, worker_credential_current
from planner.modules.context.public import PhaseBSubmission, finalize_context_manifest
from planner.modules.execution.public import (
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    RunRepository,
    StageState,
    begin_stage,
    claim_assignment,
    heartbeat_assignment,
    record_stage_result,
    schedule_ready_tasks,
)
from planner.modules.workspace import public as workspace

__all__ = ["build_worker_routes"]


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
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be an integer >= {minimum}")
    return value


def _check_worker_uow_access(
    app: App,
    uow: Any,
    basis: AuthBasis,
    *,
    workspace_id: UUID,
    worker_id: UUID,
) -> None:
    RbacAuthorizer(app.clock).admit_basis(uow, basis)
    grant = basis.actor.grant
    if grant is None or grant.kind != "worker":
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker token required")
    if not worker_credential_current(uow, grant.token_id, worker_id, now=app.clock.now()):
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker credential is not current for this worker")
    if "worker.claim" not in effective_permissions(uow, basis.actor, ScopeId(workspace_id)):
        raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires worker.claim")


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

    def _run() -> dict[str, Any]:
        run_id = RunId(_uuid(body.get("run_id"), "run_id"))
        worker_id = WorkerId(_uuid(body.get("worker_id"), "worker_id"))
        host_id = HostId(_uuid(body.get("host_id"), "host_id"))
        ttl = int(body.get("lease_ttl_seconds", 300))
        with app.uow_factory(meta, readonly=False) as uow:
            run = uow.repo(RunRepository).get(run_id)
            _check_worker_uow_access(app, uow, basis, workspace_id=run.workspace_id, worker_id=worker_id)
            raw_task = body.get("task_id")
            if raw_task is not None:
                task_id = TaskId(_uuid(raw_task, "task_id"))
            else:
                ready = schedule_ready_tasks(uow, run_id=run_id, limit=1, now=app.clock.now())
                if not ready:
                    raise Conflict(ErrorCode.NOTHING_TO_CLAIM, "No ready tasks available to claim")
                task_id = ready[0]
            assignment, lease, attempt, task = claim_assignment(
                uow,
                run_id=run_id,
                task_id=task_id,
                worker_id=worker_id,
                host_id=host_id,
                ids=app.ids,
                now=app.clock.now(),
                lease_ttl_seconds=ttl,
            )
            uow.commit()
            return {
                "assignment_id": str(assignment.id),
                "run_id": str(assignment.run_id),
                "task_id": str(task.id),
                "attempt_id": str(attempt.id),
                "worker_id": str(assignment.worker_id),
                "host_id": str(assignment.host_id),
                "fencing_token": assignment.fencing_token,
                "lease_expires_at": lease.expires_at.isoformat(),
                "state": assignment.state.value,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _assignment_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    fencing = _int_field(body.get("fencing_token"), "fencing_token")
    ttl = int(body.get("lease_ttl_seconds", 300))
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            lease = heartbeat_assignment(
                uow,
                assignment_id=assignment_id,
                fencing_token=fencing,
                now=app.clock.now(),
                lease_ttl_seconds=ttl,
            )
            uow.commit()
            return {
                "assignment_id": str(lease.assignment_id),
                "fencing_token": lease.fencing_token,
                "heartbeat_at": lease.heartbeat_at.isoformat(),
                "expires_at": lease.expires_at.isoformat(),
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _start_stage(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    fencing = _int_field(body.get("fencing_token"), "fencing_token")
    stage_id = str(body.get("stage_id", "")).strip()
    stage_type = str(body.get("stage_type", "")).strip()
    round_no = _int_field(body.get("round_no", 1), "round_no")
    if not stage_id or not stage_type:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "stage_id and stage_type are required")
    raw_dec = body.get("decision_id")
    decision_id = _uuid(raw_dec, "decision_id") if raw_dec is not None else None
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            stage = begin_stage(
                uow,
                assignment_id=assignment_id,
                fencing_token=fencing,
                stage_id=stage_id,
                stage_type=stage_type,
                round_no=round_no,
                ids=app.ids,
                now=app.clock.now(),
                decision_id=decision_id,
            )
            uow.commit()
            return {
                "stage_record_id": str(stage.id),
                "assignment_id": str(assignment_id),
                "attempt_id": str(stage.attempt_id),
                "stage_id": stage.stage_id,
                "stage_type": stage.stage_type,
                "round_no": stage.round_no,
                "state": stage.state.value,
                "fencing_token": stage.fencing_token,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=201)


async def _stage_result(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    stage_record_id = _uuid(request.path_params.get("stage_record_id"), "stage_record_id")
    body = _json_body(await request.body())
    fencing = _int_field(body.get("fencing_token"), "fencing_token")
    raw_state = str(body.get("state", "succeeded"))
    try:
        stage_state = StageState(raw_state)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid stage state {raw_state!r}") from None
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            stage = uow.repo(AttemptRepository).get_stage(stage_record_id)
            updated = record_stage_result(
                uow,
                assignment_id=assignment_id,
                fencing_token=fencing,
                stage_id=str(body.get("stage_id", stage.stage_id)),
                stage_execution_id=stage_record_id,
                state=stage_state,
                result_payload=cast("dict[str, Any] | None", body.get("result_payload")),
                output_digest=cast("str | None", body.get("output_digest")),
                error_code=cast("str | None", body.get("error_code")),
                outcome_kind=cast("str | None", body.get("outcome_kind")),
                complete_assignment=bool(body.get("complete_assignment", False)),
                now=app.clock.now(),
                ids=app.ids,
            )
            uow.commit()
            return {
                "stage_record_id": str(updated.id),
                "state": updated.state.value,
                "outcome_kind": updated.outcome_kind,
                "fencing_token": updated.fencing_token,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _release_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    fencing = _int_field(body.get("fencing_token"), "fencing_token")
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            repo = uow.repo(AssignmentRepository)
            assignment = repo.get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            if assignment.state is not AssignmentState.ACTIVE or assignment.fencing_token != fencing:
                raise Conflict(ErrorCode.LEASE_LOST, "Stale fencing_token or inactive assignment")
            released = replace(
                assignment,
                state=AssignmentState.RELEASED,
                finished_at=app.clock.now(),
                row_version=assignment.row_version + 1,
            )
            repo.save(released, expected_version=assignment.row_version)
            uow.commit()
            return {"assignment_id": str(released.id), "state": released.state.value}

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _finalize_manifest(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    manifest_id = ContextManifestId(_uuid(request.path_params.get("manifest_id"), "manifest_id"))
    body = _json_body(await request.body())
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        submission = PhaseBSubmission(
            manifest_id=manifest_id,
            draft_digest=str(body.get("draft_digest", "")),
            estimator_id=str(body.get("estimator_id", "")),
            host_meta=tuple(cast("list[dict[str, Any]]", body.get("host_meta", []))),
            facts_meta=cast("dict[str, Any]", body.get("facts_meta", {})),
            claimed_selection=cast("dict[str, Any]", body.get("claimed_selection", {})),
            rendered_prompt_digest=str(body.get("rendered_prompt_digest", "")),
            artifact_prompt_digest=str(body.get("artifact_prompt_digest", "")),
            prompt_file_version_id=FileVersionId(
                _uuid(body.get("prompt_file_version_id"), "prompt_file_version_id")
            ),
            finalized_at=str(body.get("finalized_at", app.clock.now().isoformat())),
            expected_finalization_digest=str(body.get("expected_finalization_digest", "")),
            store_host_content=bool(body.get("store_host_content", False)),
            runtime_self_loaded=tuple(cast("list[dict[str, Any]]", body.get("runtime_self_loaded", []))),
        )
        with app.uow_factory(meta, readonly=False) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            stored, verified = finalize_context_manifest(uow, submission=submission, now=app.clock.now())
            uow.commit()
            return {
                "manifest_id": str(stored.id),
                "state": stored.state.value,
                "finalization_digest": verified.finalization_digest,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


def build_worker_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct worker claim/heartbeat/stage/finalization routes."""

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
