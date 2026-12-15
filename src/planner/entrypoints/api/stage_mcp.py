"""Assignment-scoped HTTP Stage MCP endpoint with live ``VerifyStageAccess`` checks.

Remote ``orch worker`` processes forward local Unix-socket Stage MCP JSON-RPC traffic to:
    ``POST /api/v1/worker/assignments/{assignment_id}/mcp``

Every request performs live database/UoW verification of:
- token and principal status (revocation/expiry -> 401 UNAUTHENTICATED)
- worker or assignment token binding & live workspace/project permissions (revoked -> 403 FORBIDDEN)
- active assignment state, matching ``fencing_token`` == ``task.fencing_epoch``, live lease expiry,
  and optional active ``stage_record_id`` (stale/expired -> 409 LEASE_LOST / RUN_NOT_ACTIVE)
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from planner.application_bus.client import EmbeddedClient
from planner.application_bus.context import AuthBasis
from planner.bootstrap.composition import App
from planner.entrypoints.mcp.server import McpServer, handle_jsonrpc
from planner.entrypoints.mcp.session import McpSession
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, NotFound, PreconditionFailed, ValidationFailed
from planner.kernel.ids import ProjectId, RunId, ScopeId, WorkspaceId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import Isolation, RequestMeta, Surface
from planner.modules.access.public import RbacAuthorizer, effective_permissions, worker_credential_current
from planner.modules.execution.public import (
    ACTIVE_RUN_STATUSES,
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    RunRepository,
    RunTaskRepository,
    StageState,
)

from ._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from .auth import request_auth_basis
from .request_context import request_meta

__all__ = [
    "StageAccessContext",
    "build_stage_mcp_routes",
    "verify_stage_access",
]


@dataclass(frozen=True, slots=True)
class StageAccessContext:
    """Verified live stage execution authority for an assignment."""

    assignment_id: UUID
    workspace_id: WorkspaceId
    project_id: ProjectId
    run_id: RunId
    attempt_id: UUID
    worker_id: UUID
    fencing_token: int
    stage_record_id: UUID | None


def _parse_uuid(value: str | None, field: str) -> UUID:
    if not value:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} is required", details={"field": field})
    try:
        return UUID(value)
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID", details={"field": field}
        ) from None


def _parse_fencing_token(raw: object) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        parsed = int(raw.strip())
        if parsed >= 1:
            return parsed
    raise ValidationFailed(
        ErrorCode.SCHEMA_INVALID,
        "Positive integer fencing_token required (X-Planner-Fencing-Token or fencing_token param)",
        details={"field": "fencing_token"},
    )


def verify_stage_access(  # noqa: PLR0912 -- explicit live security checks
    app: App,
    *,
    basis: AuthBasis,
    meta: RequestMeta,
    assignment_id: UUID,
    fencing_token: int,
    stage_record_id: UUID | None = None,
) -> StageAccessContext:
    """Verify live credential, permissions, fencing token, lease, run, and optional stage state."""
    authorizer = RbacAuthorizer(app.clock)
    now = app.clock.now()
    with app.uow_factory(meta, readonly=True, isolation=Isolation.REPEATABLE_READ) as uow:
        # 1. Live token / principal admission (revoked/expired -> 401 UNAUTHENTICATED).
        authorizer.admit_basis(uow, basis)

        grant = basis.actor.grant
        if grant is None or grant.kind not in {"worker", "assignment"}:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "Stage MCP requires a worker or assignment token",
                details={"reason": "stage_token_kind_forbidden"},
            )

        assignment_repo = uow.repo(AssignmentRepository)
        try:
            assignment = assignment_repo.get(assignment_id)
            lease = assignment_repo.get_lease(assignment_id)
        except NotFound:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "Assignment not found",
                details={"assignment_id": str(assignment_id)},
            ) from None
        task = uow.repo(RunTaskRepository).get(assignment.task_id)
        run = uow.repo(RunRepository).get(assignment.run_id)

        # 2. Live token binding & permission checks (revoked permissions -> 403 FORBIDDEN).
        if grant.kind == "worker":
            if grant.worker_id is not None and grant.worker_id != assignment.worker_id:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Worker token is bound to a different worker",
                    details={"assignment_id": str(assignment_id)},
                )
            if not worker_credential_current(uow, grant.token_id, assignment.worker_id, now=now):
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Worker credential is no longer valid for this worker",
                    details={"assignment_id": str(assignment_id)},
                )
            ws_perms = effective_permissions(uow, basis.actor, ScopeId(assignment.workspace_id))
            if "worker.claim" not in ws_perms:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Worker authority (worker.claim) was revoked",
                    details={"reason": "worker_permission_revoked", "assignment_id": str(assignment_id)},
                )
            proj_perms = effective_permissions(uow, basis.actor, ScopeId(run.project_id))
            if "project.read" not in proj_perms:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Project read authority was revoked for worker",
                    details={"reason": "project_permission_revoked", "project_id": str(run.project_id)},
                )
        else:
            if grant.assignment_id != assignment.id:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Assignment token does not match assignment_id",
                    details={"assignment_id": str(assignment_id)},
                )
            proj_perms = effective_permissions(uow, basis.actor, ScopeId(run.project_id))
            if "project.read" not in proj_perms:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Assignment token lacks project.read",
                    details={"reason": "project_permission_revoked", "project_id": str(run.project_id)},
                )

        # 3. Live assignment state, fencing token, lease expiry, run state, and stage state.
        if assignment.state is not AssignmentState.ACTIVE:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                f"Assignment {assignment_id} is no longer active ({assignment.state.value})",
                details={"assignment_id": str(assignment_id), "state": assignment.state.value},
            )
        if fencing_token != assignment.fencing_token or fencing_token != task.fencing_epoch:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "Stale or mismatched fencing_token rejected",
                details={
                    "assignment_id": str(assignment_id),
                    "supplied_fencing_token": fencing_token,
                    "current_fencing_token": task.fencing_epoch,
                },
            )
        if now >= lease.expires_at:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "Assignment lease has expired",
                details={"assignment_id": str(assignment_id), "expires_at": lease.expires_at.isoformat()},
            )
        if run.emergency_stopped or run.status not in ACTIVE_RUN_STATUSES:
            raise PreconditionFailed(
                ErrorCode.RUN_NOT_ACTIVE,
                "Run is not active",
                details={"run_id": str(run.id), "status": run.status.value},
            )
        if run.deadline_at is not None and now >= run.deadline_at:
            raise PreconditionFailed(
                ErrorCode.RUN_NOT_ACTIVE,
                "Run deadline has elapsed",
                details={"run_id": str(run.id)},
            )
        if stage_record_id is not None:
            stage = uow.repo(AttemptRepository).get_stage(stage_record_id)
            if (
                stage.attempt_id != assignment.attempt_id
                or stage.state is not StageState.RUNNING
                or stage.fencing_token != fencing_token
            ):
                raise Conflict(
                    ErrorCode.LEASE_LOST,
                    "Stage record is not actively running under this assignment fencing_token",
                    details={
                        "assignment_id": str(assignment_id),
                        "stage_record_id": str(stage_record_id),
                        "stage_state": stage.state.value,
                    },
                )

        return StageAccessContext(
            assignment_id=assignment.id,
            workspace_id=assignment.workspace_id,
            project_id=run.project_id,
            run_id=run.id,
            attempt_id=assignment.attempt_id,
            worker_id=assignment.worker_id,
            fencing_token=fencing_token,
            stage_record_id=stage_record_id,
        )


def _extract_stage_meta(
    request: Request, payload: JsonValue
) -> tuple[int, UUID | None, frozenset[str] | None]:
    meta_dict: Mapping[str, Any] = {}
    if isinstance(payload, dict):
        params = payload.get("params")
        if isinstance(params, dict):
            raw_meta = params.get("_meta")
            if isinstance(raw_meta, dict):
                meta_dict = raw_meta
    raw_fencing: object = (
        request.headers.get("x-planner-fencing-token")
        or request.query_params.get("fencing_token")
        or meta_dict.get("fencing_token")
    )
    fencing = _parse_fencing_token(raw_fencing)

    raw_stage = (
        request.headers.get("x-planner-stage-record-id")
        or request.query_params.get("stage_record_id")
        or meta_dict.get("stage_record_id")
    )
    stage_id = _parse_uuid(str(raw_stage), "stage_record_id") if raw_stage else None

    raw_tools = request.headers.get("x-planner-stage-tools")
    tools: frozenset[str] | None = None
    if raw_tools is not None and raw_tools.strip():
        tools = frozenset(part.strip() for part in raw_tools.split(",") if part.strip())
    return fencing, stage_id, tools


def _strip_transport_meta(payload: JsonValue) -> JsonValue:
    if isinstance(payload, dict) and isinstance(payload.get("params"), dict):
        params = dict(cast("JsonObject", payload["params"]))
        params.pop("_meta", None)
        return {**payload, "params": params}
    return payload


def _dispatch_stage_mcp_sync(
    app: App,
    *,
    basis: AuthBasis,
    meta: RequestMeta,
    assignment_id: UUID,
    fencing_token: int,
    stage_record_id: UUID | None,
    stage_tools: frozenset[str] | None,
    message: JsonValue,
) -> JsonObject | None:
    access_ctx = verify_stage_access(
        app,
        basis=basis,
        meta=meta,
        assignment_id=assignment_id,
        fencing_token=fencing_token,
        stage_record_id=stage_record_id,
    )
    client = app.client(actor=basis.actor, surface=Surface.MCP)
    if isinstance(client, EmbeddedClient):
        client = client.for_request(meta, auth_basis=basis)
    session = McpSession(
        actor=basis.actor,
        project_id=access_ctx.project_id,
        workspace_id=access_ctx.workspace_id,
        client=client,
        stage_tools=stage_tools,
        run_id_override=access_ctx.run_id,
        assignment_id_override=access_ctx.assignment_id,
        app=app,
    )
    server = McpServer(session)
    return handle_jsonrpc(server, _strip_transport_meta(message))


def build_stage_mcp_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Build ``POST /api/v1/worker/assignments/{assignment_id}/mcp`` and stage access query route."""

    async def stage_mcp_endpoint(request: Request) -> Response:
        assignment_id = _parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
        basis = request_auth_basis(request)
        meta = request_meta(request)
        raw_body = await request.body()
        try:
            message = cast("JsonValue", json.loads(raw_body.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid JSON-RPC request body") from None
        fencing_token, stage_record_id, stage_tools = _extract_stage_meta(request, message)
        rpc_response = await run_in_threadpool(
            _dispatch_stage_mcp_sync,
            app,
            basis=basis,
            meta=meta,
            assignment_id=assignment_id,
            fencing_token=fencing_token,
            stage_record_id=stage_record_id,
            stage_tools=stage_tools,
            message=message,
        )
        if rpc_response is None:
            return Response(status_code=204)
        return JSONResponse(rpc_response, status_code=200)

    async def verify_stage_access_endpoint(request: Request) -> Response:
        stage_record_id = _parse_uuid(request.path_params.get("stage_record_id"), "stage_record_id")
        assignment_id = _parse_uuid(request.query_params.get("assignment_id"), "assignment_id")
        fencing_token = _parse_fencing_token(
            request.headers.get("x-planner-fencing-token") or request.query_params.get("fencing_token")
        )
        basis = request_auth_basis(request)
        meta = request_meta(request)
        ctx = await run_in_threadpool(
            verify_stage_access,
            app,
            basis=basis,
            meta=meta,
            assignment_id=assignment_id,
            fencing_token=fencing_token,
            stage_record_id=stage_record_id,
        )
        return JSONResponse(
            {
                "admitted": True,
                "assignment_id": str(ctx.assignment_id),
                "workspace_id": str(ctx.workspace_id),
                "project_id": str(ctx.project_id),
                "run_id": str(ctx.run_id),
                "attempt_id": str(ctx.attempt_id),
                "worker_id": str(ctx.worker_id),
                "fencing_token": ctx.fencing_token,
                "stage_record_id": str(ctx.stage_record_id) if ctx.stage_record_id else None,
            },
            status_code=200,
        )

    return (
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/mcp",
            stage_mcp_endpoint,
            methods=("POST",),
            name="worker_assignment_stage_mcp",
        ),
        AsgiRoute(
            "/api/v1/worker/stages/{stage_record_id}/access",
            verify_stage_access_endpoint,
            methods=("GET",),
            name="worker_verify_stage_access",
        ),
    )
