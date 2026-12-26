"""Shared web route parsers, response helpers, RBAC guards, and idempotency helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from planner.application_bus.client import EmbeddedClient, QueryMeta
from planner.application_bus.context import AuthBasis
from planner.application_bus.ports import EventReader, IdempotencyReceipt, IdempotencyStore
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    JSONResponse,
    Request,
    Response,
    run_in_threadpool,
)
from planner.entrypoints.api._request import read_json_body
from planner.entrypoints.api.auth import (
    request_auth_basis,
)
from planner.entrypoints.api.etag import encode_etag, parse_if_none_match
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    Forbidden,
    ValidationFailed,
)
from planner.kernel.ids import (
    ProjectId,
    RunId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWork
from planner.kernel.scopes import ScopeRef
from planner.modules.access.public import (
    effective_permissions,
)
from planner.modules.execution.public import (
    DecisionRequest,
    InboxRepository,
    Run,
    RunRepository,
    RunStatus,
)
from planner.modules.extensions.public import ResourceVersionView
from planner.platform.config.store import ConfigStore, ScopeTree

TERMINAL_RUN_STATUS_WIRE: Mapping[RunStatus, str] = {
    RunStatus.COMPLETED: "succeeded",
}
ATTEMPT_LIVE_RECHECK_SECONDS = 5.0
READINESS_OPERATION = "execution.revision_readiness"
READINESS_TTL = timedelta(minutes=30)


def parse_uuid(raw: object, field: str) -> UUID:
    if not isinstance(raw, str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID", details={"field": field})
    try:
        return UUID(raw.strip())
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID", details={"field": field}
        ) from None


def opt_uuid(raw: str | None, field: str) -> UUID | None:
    if raw is None or not raw.strip():
        return None
    return parse_uuid(raw, field)


def opt_int(raw: str | None, field: str, *, minimum: int | None = None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw)
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field}", details={"field": field}
        ) from None
    if minimum is not None and val < minimum:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{field} must be >= {minimum}",
            details={"field": field},
        )
    return val


def opt_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid boolean query value {raw!r}")


json_body = read_json_body


def bound_client(request: Request) -> tuple[EmbeddedClient, AuthBasis, RequestMeta]:
    basis = request_auth_basis(request)
    meta = request_meta(request)
    core: App = request.app.state.core
    client = core.client(actor=basis.actor, surface=Surface.API)
    if not isinstance(client, EmbeddedClient):
        raise TypeError("HTTP API requires an embedded control-plane client")
    return client.for_request(meta, auth_basis=basis), basis, meta


def compact(data: Mapping[str, Any], *, keep: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None or k in keep}


def serialized(result: object) -> dict[str, Any]:
    if hasattr(result, "to_json"):
        return cast("dict[str, Any]", cast("Any", result).to_json())
    if is_dataclass(result) and not isinstance(result, type):
        return asdict(result)
    if isinstance(result, Mapping):
        return dict(cast("Mapping[str, Any]", result))
    raise TypeError(f"Unsupported response payload type: {type(result)!r}")


def cursor_headers(qmeta: QueryMeta, headers: dict[str, str] | None = None) -> dict[str, str]:
    merged = dict(headers or {})
    if qmeta.events_cursor is not None:
        merged["Planner-Events-Cursor"] = str(qmeta.events_cursor)
    return merged


async def ask_response(
    request: Request,
    dto: object,
    *,
    etag_from: str | None = None,
) -> Response:
    client, _basis, _meta = bound_client(request)
    result, qmeta = await run_in_threadpool(client.ask_with_meta, dto)
    payload = serialized(result)
    headers = cursor_headers(qmeta)
    if etag_from is not None:
        raw_ver = payload.get(etag_from)
        if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 1:
            etag = encode_etag(raw_ver)
            headers["ETag"] = etag
            inm = parse_if_none_match(request.headers.get("if-none-match"))
            if inm is not None and (inm == "*" or inm == etag):
                return Response(status_code=304, headers=headers)
    return JSONResponse(payload, status_code=200, headers=headers)


async def dispatch_response(
    request: Request,
    dto: object,
    *,
    status_code: int = 200,
    etag_from: str | None = None,
    etag_path: tuple[str, ...] | None = None,
) -> Response:
    client, _basis, _meta = bound_client(request)
    result, replayed = await run_in_threadpool(client.dispatch_with_meta, dto)
    payload = serialized(result)
    headers: dict[str, str] = {}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    ver: object = None
    if etag_path is not None:
        cur: object = payload
        for key in etag_path:
            cur = cast("Mapping[str, object]", cur).get(key) if isinstance(cur, Mapping) else None
        ver = cur
    elif etag_from is not None:
        ver = payload.get(etag_from)
    if isinstance(ver, int) and not isinstance(ver, bool) and ver >= 1:
        headers["ETag"] = encode_etag(ver)
    return JSONResponse(payload, status_code=status_code, headers=headers)


def require_scope_permission(
    uow: UnitOfWork,
    basis: AuthBasis,
    scope_id: ScopeId,
    permission: str,
) -> None:
    perms = effective_permissions(uow, basis.actor, scope_id)
    if permission not in perms:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            f"Missing permission {permission!r}",
            details={"permission": permission, "scope_id": str(scope_id)},
        )


def settings_scope_json(raw_scope: str) -> dict[str, Any]:
    text = raw_scope.replace("%3A", ":").replace("%3a", ":").strip()
    if text == "instance":
        return {"level": "instance"}
    level, sep, raw_id = text.partition(":")
    if not sep or level not in {"workspace", "project", "plan", "run", "host"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid settings scope {raw_scope!r}",
            details={"field": "scope"},
        )
    return {"level": level, "scope_id": str(parse_uuid(raw_id, "scope"))}


def cursor_for_workspace(uow: UnitOfWork, workspace_id: WorkspaceId | None) -> int | None:
    if workspace_id is None:
        return None
    return uow.repo(EventReader).head_workspace_seq(workspace_id)


def cursor_headers_int(cursor: int | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    if cursor is not None:
        headers["Planner-Events-Cursor"] = str(cursor)
    return headers


def run_wire_status(status: RunStatus) -> str:
    return TERMINAL_RUN_STATUS_WIRE.get(status, status.value)


def extract_idempotency_receipt(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
) -> dict[str, Any] | None:
    if meta.idempotency_key is None:
        return None
    rec = uow.repo(IdempotencyStore).get(
        workspace_id, basis.actor.principal_id, operation, meta.idempotency_key
    )
    if rec is None:
        return None
    if rec.request_digest != req_digest:
        raise Conflict(
            ErrorCode.IDEMPOTENCY_KEY_REUSED,
            f"Idempotency-Key reused with a different request payload for {operation}",
            details={"operation": operation},
        )
    return dict(cast("Mapping[str, Any]", rec.result))


def save_idempotency_receipt(
    uow: UnitOfWork,
    *,
    app: App,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
    response_json: Mapping[str, Any],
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
            result=dict(response_json),
            created_at=app.clock.now(),
            expires_at=app.bus.safe_retry_deadline(),
        )
    )


def list_project_runs_sync(uow: UnitOfWork, project_id: ProjectId) -> list[Run]:
    return list(uow.repo(RunRepository).list_for_project(project_id, limit=100))


def list_decision_requests_for_scope(
    uow: UnitOfWork,
    *,
    scope_kind: str,
    scope_id: UUID,
) -> list[DecisionRequest]:
    inbox = uow.repo(InboxRepository)
    if scope_kind == "project":
        return list(inbox.list_for_project(ProjectId(scope_id), limit=200))
    return list(inbox.list_for_run(RunId(scope_id), limit=200))


def read_config_entries_map(app: App, uow: UnitOfWork, *, scope: ScopeRef) -> dict[str, Any]:
    effective = app.config.effective(uow.repo(ConfigStore), uow.repo(ScopeTree), scope)
    out: dict[str, Any] = {}
    for sec in app.settings.sections():
        for key in sec.keys:
            spec = app.settings.find(key)
            if spec is not None and spec.chain.value == "work":
                out[key] = effective.get(key)
    return out


def query_scope(request: Request) -> dict[str, Any]:
    """Parse the ``scope`` query parameter for settings routes (defaulting to ``instance``)."""
    raw = request.query_params.get("scope") or "instance"
    return settings_scope_json(raw)


def extension_summary(view: ResourceVersionView) -> dict[str, Any]:
    """Serialize a built-in extension resource version into the list/candidate summary shape."""
    return {
        "resource_version_id": str(view.resource_version_id),
        "kind": view.kind.value,
        "key": view.key,
        "version": view.version,
        "digest": view.digest,
        "pack_version_id": str(view.pack_version_id),
        "quarantined": False,
    }
