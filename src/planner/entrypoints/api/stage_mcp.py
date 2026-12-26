"""Assignment-scoped HTTP Stage MCP endpoint with live ``VerifyStageAccess`` checks.

Remote ``orch worker`` processes forward local Unix-socket Stage MCP JSON-RPC traffic to:
    ``POST /api/v1/worker/assignments/{assignment_id}/mcp``

Transport headers follow ``orch-worker`` protocol (``X-Orch-Fencing-Token``,
``X-Orch-Attempt-Id``, ``X-Orch-Worker-Id``, ``X-Orch-Stage-Record-Id``,
``X-Orch-Step-Id``) with ``X-Planner-*`` aliases supported for compatibility.

Every request performs live database/UoW verification of:
- token and principal status (revocation/expiry -> 401 UNAUTHENTICATED)
- worker or assignment token binding & live workspace/project permissions (revoked -> 403 FORBIDDEN)
- active assignment state, matching ``fencing_token`` == ``task.fencing_epoch``, matching
  ``attempt_id``/``worker_id``, live lease expiry, run state, and optional active
  ``stage_record_id`` (stale/expired -> 409 LEASE_LOST / RUN_NOT_ACTIVE)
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
from planner.entrypoints.mcp.truncation import AuthoringReceipts
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, NotFound, PreconditionFailed, ValidationFailed
from planner.kernel.ids import ProjectId, RunId, ScopeId, TaskId, WorkspaceId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import Isolation, RequestMeta, Surface
from planner.modules.access.public import RbacAuthorizer, effective_permissions, worker_credential_current
from planner.modules.execution.public import (
    ACTIVE_RUN_STATUSES,
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    ExecutionBundleRepository,
    RunRepository,
    RunTaskRepository,
    StageState,
)

from ._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from .auth import request_auth_basis
from .live_attempts import get_attempt_live_broker
from .middleware import BodyPolicy
from .request_context import request_meta

__all__ = [
    "STAGE_MCP_BODY_POLICIES",
    "StageAccessContext",
    "build_stage_mcp_routes",
    "verify_stage_access",
]

STAGE_MCP_BODY_POLICIES: tuple[BodyPolicy, ...] = (
    BodyPolicy("POST", "/api/v1/worker/assignments/{assignment_id}/mcp", allow_empty_body=False),
)


@dataclass(frozen=True, slots=True)
class StageAccessContext:
    """Verified live stage execution authority for an assignment."""

    assignment_id: UUID
    workspace_id: WorkspaceId
    project_id: ProjectId
    run_id: RunId
    task_id: TaskId
    attempt_id: UUID
    worker_id: UUID
    fencing_token: int
    stage_record_id: UUID | None
    step_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _StageTransportMeta:
    fencing_token: int
    attempt_id: UUID | None
    worker_id: UUID | None
    stage_record_id: UUID | None
    step_id: UUID | None
    stage_tools: frozenset[str] | None


def _parse_uuid(value: str | None, field: str) -> UUID:
    if not value:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} is required", details={"field": field})
    try:
        return UUID(value.strip())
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
        (
            "Positive integer fencing_token required "
            "(X-Orch-Fencing-Token, X-Planner-Fencing-Token, or fencing_token param)"
        ),
        details={"field": "fencing_token"},
    )


def _header_pair(request: Request, primary: str, alias: str, *, field: str) -> str | None:
    first_vals = [v.strip() for v in request.headers.getlist(primary) if v.strip()]
    second_vals = [v.strip() for v in request.headers.getlist(alias) if v.strip()]
    if len(set(first_vals)) > 1 or len(set(second_vals)) > 1:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Conflicting duplicate {primary} or {alias} headers",
            details={"field": field},
        )
    first_val = first_vals[0] if first_vals else None
    second_val = second_vals[0] if second_vals else None
    if first_val is not None and second_val is not None and first_val != second_val:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Conflicting {primary} and {alias} headers",
            details={"field": field},
        )
    return first_val if first_val is not None else second_val


def _server_allowed_stage_tools(
    app: App,
    meta: RequestMeta,
    access_ctx: StageAccessContext,
) -> frozenset[str] | None:
    """Resolve stage-declared tool allowlist from ``ExecutionBundle.workflow_definition``."""
    if access_ctx.stage_record_id is None:
        return None
    with app.uow_factory(meta, readonly=True) as uow:
        try:
            stage = uow.repo(AttemptRepository).get_stage(access_ctx.stage_record_id)
            bundle = uow.repo(ExecutionBundleRepository).get(access_ctx.run_id)
        except NotFound:
            return None
    raw_stages = bundle.workflow_definition.get("stages")
    if not isinstance(raw_stages, list):
        return None
    for item in cast("list[object]", raw_stages):
        if not isinstance(item, Mapping):
            continue
        stage_def = cast("Mapping[str, Any]", item)
        if stage_def.get("id") != stage.stage_id:
            continue
        raw_tools: object = stage_def.get("stage_tools")
        if raw_tools is None and isinstance(stage_def.get("params"), Mapping):
            raw_tools = cast("Mapping[str, Any]", stage_def["params"]).get("stage_tools")
        if isinstance(raw_tools, list):
            return frozenset(
                str(t).strip() for t in cast("list[object]", raw_tools) if isinstance(t, str) and t.strip()
            )
    return None


def verify_stage_access(  # noqa: PLR0912, PLR0913 -- explicit live security checks
    app: App,
    *,
    basis: AuthBasis,
    meta: RequestMeta,
    assignment_id: UUID,
    fencing_token: int,
    stage_record_id: UUID | None = None,
    attempt_id: UUID | None = None,
    worker_id: UUID | None = None,
    step_id: UUID | None = None,
) -> StageAccessContext:
    """Verify live credential, permissions, fencing token, lease, attempt, worker, run, and stage state."""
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
        if worker_id is not None and worker_id != assignment.worker_id:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "X-Orch-Worker-Id does not match assignment worker_id",
                details={"assignment_id": str(assignment_id)},
            )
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
            if step_id is not None and grant.step_id is not None and grant.step_id != step_id:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Assignment token step_id does not match X-Orch-Step-Id",
                    details={"assignment_id": str(assignment_id)},
                )
            proj_perms = effective_permissions(uow, basis.actor, ScopeId(run.project_id))
            if "project.read" not in proj_perms:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    "Assignment token lacks project.read",
                    details={"reason": "project_permission_revoked", "project_id": str(run.project_id)},
                )

        # 3. Live assignment state, fencing token, attempt binding, lease expiry, run state, and stage state.
        if assignment.state is not AssignmentState.ACTIVE:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                f"Assignment {assignment_id} is no longer active ({assignment.state.value})",
                details={"assignment_id": str(assignment_id), "state": assignment.state.value},
            )
        if attempt_id is not None and attempt_id != assignment.attempt_id:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "Stale or mismatched attempt_id rejected",
                details={
                    "assignment_id": str(assignment_id),
                    "supplied_attempt_id": str(attempt_id),
                    "active_attempt_id": str(assignment.attempt_id),
                },
            )
        if task.current_attempt_id != assignment.attempt_id:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "Assignment attempt is no longer the task's active attempt",
                details={"assignment_id": str(assignment_id), "task_id": str(task.id)},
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
            try:
                stage = uow.repo(AttemptRepository).get_stage(stage_record_id)
            except NotFound:
                raise Conflict(
                    ErrorCode.LEASE_LOST,
                    "Stage record not found for active assignment",
                    details={
                        "assignment_id": str(assignment_id),
                        "stage_record_id": str(stage_record_id),
                    },
                ) from None
            if (
                stage.attempt_id != assignment.attempt_id
                or stage.task_id != assignment.task_id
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
            task_id=assignment.task_id,
            attempt_id=assignment.attempt_id,
            worker_id=assignment.worker_id,
            fencing_token=fencing_token,
            stage_record_id=stage_record_id,
            step_id=step_id,
        )


def _extract_stage_meta(request: Request, payload: JsonValue) -> _StageTransportMeta:
    meta_dict: Mapping[str, Any] = {}
    if isinstance(payload, dict):
        params = payload.get("params")
        if isinstance(params, dict):
            raw_meta = params.get("_meta")
            if isinstance(raw_meta, dict):
                meta_dict = raw_meta

    raw_fencing: object = (
        _header_pair(request, "x-orch-fencing-token", "x-planner-fencing-token", field="fencing_token")
        or request.query_params.get("fencing_token")
        or meta_dict.get("fencing_token")
    )
    fencing = _parse_fencing_token(raw_fencing)

    raw_attempt = (
        _header_pair(request, "x-orch-attempt-id", "x-planner-attempt-id", field="attempt_id")
        or request.query_params.get("attempt_id")
        or meta_dict.get("attempt_id")
    )
    attempt_id = _parse_uuid(str(raw_attempt), "attempt_id") if raw_attempt else None

    raw_worker = (
        _header_pair(request, "x-orch-worker-id", "x-planner-worker-id", field="worker_id")
        or request.query_params.get("worker_id")
        or meta_dict.get("worker_id")
    )
    worker_id = _parse_uuid(str(raw_worker), "worker_id") if raw_worker else None

    raw_stage = (
        _header_pair(request, "x-orch-stage-record-id", "x-planner-stage-record-id", field="stage_record_id")
        or request.query_params.get("stage_record_id")
        or meta_dict.get("stage_record_id")
    )
    stage_id = _parse_uuid(str(raw_stage), "stage_record_id") if raw_stage else None

    raw_step = (
        _header_pair(request, "x-orch-step-id", "x-planner-step-id", field="step_id")
        or request.query_params.get("step_id")
        or meta_dict.get("step_id")
    )
    step_id = _parse_uuid(str(raw_step), "step_id") if raw_step else None

    raw_tools = _header_pair(request, "x-orch-stage-tools", "x-planner-stage-tools", field="stage_tools")
    tools: frozenset[str] | None = None
    if raw_tools is not None and raw_tools.strip():
        tools = frozenset(part.strip() for part in raw_tools.split(",") if part.strip())

    return _StageTransportMeta(
        fencing_token=fencing,
        attempt_id=attempt_id,
        worker_id=worker_id,
        stage_record_id=stage_id,
        step_id=step_id,
        stage_tools=tools,
    )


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
    transport: _StageTransportMeta,
    receipts: AuthoringReceipts,
    message: JsonValue,
) -> JsonObject | None:
    access_ctx = verify_stage_access(
        app,
        basis=basis,
        meta=meta,
        assignment_id=assignment_id,
        fencing_token=transport.fencing_token,
        stage_record_id=transport.stage_record_id,
        attempt_id=transport.attempt_id,
        worker_id=transport.worker_id,
        step_id=transport.step_id,
    )
    client = app.client(actor=basis.actor, surface=Surface.MCP)
    if isinstance(client, EmbeddedClient):
        client = client.for_request(meta, auth_basis=basis)
    server_tools = _server_allowed_stage_tools(app, meta, access_ctx)
    if server_tools is not None and transport.stage_tools is not None:
        effective_tools: frozenset[str] | None = server_tools & transport.stage_tools
    elif server_tools is not None:
        effective_tools = server_tools
    else:
        effective_tools = transport.stage_tools
    session = McpSession(
        actor=basis.actor,
        project_id=access_ctx.project_id,
        workspace_id=access_ctx.workspace_id,
        client=client,
        stage_tools=effective_tools,
        run_id_override=access_ctx.run_id,
        task_id_override=access_ctx.task_id,
        assignment_id_override=access_ctx.assignment_id,
        step_id_override=access_ctx.step_id,
        app=app,
    )
    server = McpServer(session, receipts=receipts)
    response = handle_jsonrpc(server, _strip_transport_meta(message))
    if (
        isinstance(message, Mapping)
        and message.get("method") == "tools/call"
        and response is not None
        and "error" not in response
    ):
        params = message.get("params")
        if isinstance(params, Mapping) and params.get("name") == "planner_record_note":
            args = params.get("arguments")
            note = args.get("note") if isinstance(args, Mapping) else None
            if isinstance(note, str) and note.strip():
                safe_note = app.redactor.text(note.strip())
                get_attempt_live_broker(app).publish_event(
                    access_ctx.attempt_id,
                    "text_delta",
                    {
                        "type": "text_delta",
                        "channel": "assistant",
                        "text": safe_note,
                        "at": meta.received_at.isoformat(),
                    },
                )
    return response


def build_stage_mcp_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Build ``POST /api/v1/worker/assignments/{assignment_id}/mcp`` and stage access query route."""
    shared_receipts = AuthoringReceipts()

    async def stage_mcp_endpoint(request: Request) -> Response:
        assignment_id = _parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
        basis = request_auth_basis(request)
        meta = request_meta(request)
        raw_body = await request.body()
        try:
            message = cast("JsonValue", json.loads(raw_body.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid JSON-RPC request body") from None
        transport = _extract_stage_meta(request, message)
        rpc_response = await run_in_threadpool(
            _dispatch_stage_mcp_sync,
            app,
            basis=basis,
            meta=meta,
            assignment_id=assignment_id,
            transport=transport,
            receipts=shared_receipts,
            message=message,
        )
        if rpc_response is None:
            # orch-worker parses every 2xx Stage MCP response as JSON (client.rs:handle_json_response).
            return JSONResponse({"jsonrpc": "2.0", "result": {}}, status_code=200)
        return JSONResponse(rpc_response, status_code=200)

    async def verify_stage_access_endpoint(request: Request) -> Response:
        stage_record_id = _parse_uuid(request.path_params.get("stage_record_id"), "stage_record_id")
        assignment_id = _parse_uuid(request.query_params.get("assignment_id"), "assignment_id")
        fencing_token = _parse_fencing_token(
            _header_pair(request, "x-orch-fencing-token", "x-planner-fencing-token", field="fencing_token")
            or request.query_params.get("fencing_token")
        )
        raw_attempt = _header_pair(
            request, "x-orch-attempt-id", "x-planner-attempt-id", field="attempt_id"
        ) or request.query_params.get("attempt_id")
        attempt_id = _parse_uuid(raw_attempt, "attempt_id") if raw_attempt else None
        raw_worker = _header_pair(
            request, "x-orch-worker-id", "x-planner-worker-id", field="worker_id"
        ) or request.query_params.get("worker_id")
        worker_id = _parse_uuid(raw_worker, "worker_id") if raw_worker else None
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
            attempt_id=attempt_id,
            worker_id=worker_id,
        )
        return JSONResponse(
            {
                "admitted": True,
                "assignment_id": str(ctx.assignment_id),
                "workspace_id": str(ctx.workspace_id),
                "project_id": str(ctx.project_id),
                "run_id": str(ctx.run_id),
                "task_id": str(ctx.task_id),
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
