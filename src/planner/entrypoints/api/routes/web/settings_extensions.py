"""Configuration settings, extensions, and policy intent web routes."""

from __future__ import annotations

from functools import partial
from typing import Any, Literal, cast

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    JSONResponse,
    Request,
    Response,
)
from planner.entrypoints.api.auth import request_auth_basis
from planner.entrypoints.api.etag import parse_if_match, parse_if_none_match
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import NotFound, ValidationFailed
from planner.modules.extensions.public import (
    ResourceKind,
    builtin_resource_view,
    builtin_resources_root,
    load_builtin_resources,
)
from planner.modules.settings.generated.commands import (
    ImportConfig,
    LockValue,
    LockValueScope,
    RemoveValue,
    SetValue,
    UnlockValue,
    UnlockValueScope,
    UnsetValue,
)
from planner.modules.settings.generated.queries import (
    ExplainConfig,
    ExportConfig,
    GetHistory,
    GetSchema,
    ListEntries,
)

from ._shared import (
    ask_response,
    compact,
    dispatch_response,
    extension_summary,
    json_body,
    opt_bool,
    opt_int,
    opt_uuid,
    query_scope,
    settings_scope_json,
)

__all__ = ["build_settings_extension_routes"]


def _entry_expected_version(request: Request) -> int | None:
    inm = parse_if_none_match(request.headers.get("if-none-match"))
    if inm == "*":
        return 0
    return parse_if_match(request.headers.get("if-match"), required=False)


async def _config_explain(request: Request) -> Response:
    q = request.query_params
    keys_param = q.get("keys")
    dto = ExplainConfig.from_json(
        compact(
            {
                "scope": query_scope(request),
                "keys": [k for k in keys_param.split(",") if k] if keys_param else None,
                "section": q.get("section") or None,
                "include_defaults_only": opt_bool(q.get("include_defaults_only"), True),
                "detail": q.get("detail") or "full",
            }
        )
    )
    return await ask_response(request, dto)


async def _config_effective(request: Request) -> Response:
    q = request.query_params
    keys_param = q.get("keys")
    dto = ExplainConfig.from_json(
        compact(
            {
                "scope": query_scope(request),
                "keys": [k for k in keys_param.split(",") if k] if keys_param else None,
                "section": q.get("section") or None,
                "include_defaults_only": True,
                "detail": "full",
            }
        )
    )
    return await ask_response(request, dto)


async def _config_schema(request: Request) -> Response:
    q = request.query_params
    scope_raw = q.get("scope")
    dto = GetSchema.from_json(
        compact(
            {
                "section": q.get("section") or None,
                "scope": settings_scope_json(scope_raw) if scope_raw else None,
            }
        )
    )
    return await ask_response(request, dto)


async def _config_entries(request: Request) -> Response:
    q = request.query_params
    scope_raw = q.get("scope")
    dto = ListEntries.from_json(
        compact(
            {
                "scope": settings_scope_json(scope_raw) if scope_raw else None,
                "level": q.get("level") or None,
                "key_prefix": q.get("key_prefix") or None,
                "after": q.get("after") or None,
                "limit": opt_int(q.get("limit"), "limit", minimum=1) or 50,
            }
        )
    )
    return await ask_response(request, dto)


async def _config_export(request: Request) -> Response:
    q = request.query_params
    dto = ExportConfig.from_json(
        compact(
            {
                "scope": query_scope(request),
                "format": q.get("format") or "json",
                "portable_only": opt_bool(q.get("portable_only"), True),
            }
        )
    )
    return await ask_response(request, dto)


async def _config_history(request: Request) -> Response:
    q = request.query_params
    scope_raw = q.get("scope")
    dto = GetHistory.from_json(
        compact(
            {
                "scope": settings_scope_json(scope_raw) if scope_raw else None,
                "key": q.get("key") or None,
                "after": q.get("after") or None,
                "limit": opt_int(q.get("limit"), "limit", minimum=1) or 50,
            }
        )
    )
    return await ask_response(request, dto)


async def _config_import(request: Request) -> Response:
    body = await json_body(request)
    dto = ImportConfig.from_json(compact(body, keep=frozenset({"document"})))
    return await dispatch_response(request, dto)


async def _config_set_entry(request: Request) -> Response:
    body = await json_body(request)
    scope = settings_scope_json(request.path_params["scope"])
    key = request.path_params["key"]
    expected = body.get("expected_row_version")
    if expected is None:
        expected = _entry_expected_version(request)
    dto = SetValue.from_json(
        compact(
            {
                "scope": scope,
                "key": key,
                "value": body.get("value"),
                "mode": body.get("mode", "set"),
                "locked": body.get("locked"),
                "reason": body.get("reason", ""),
                "confirmed": bool(body.get("confirmed", False)),
                "expected_row_version": expected,
            },
            keep=frozenset({"value"}),
        )
    )
    return await dispatch_response(request, dto, etag_path=("entry", "row_version"))


async def _config_remove_entry(request: Request) -> Response:
    body = await json_body(request, allow_empty=True)
    expected = body.get("expected_row_version") or parse_if_match(
        request.headers.get("if-match"), required=False
    )
    dto = RemoveValue.from_json(
        compact(
            {
                "scope": settings_scope_json(request.path_params["scope"]),
                "key": request.path_params["key"],
                "expected_row_version": expected,
                "reason": body.get("reason", ""),
                "confirmed": bool(body.get("confirmed", False)),
            }
        )
    )
    return await dispatch_response(request, dto)


async def _config_unset_entry(request: Request) -> Response:
    body = await json_body(request, allow_empty=True)
    expected = body.get("expected_row_version")
    if expected is None:
        expected = _entry_expected_version(request)
    dto = UnsetValue.from_json(
        compact(
            {
                "scope": settings_scope_json(request.path_params["scope"]),
                "key": request.path_params["key"],
                "expected_row_version": expected,
                "reason": body.get("reason", ""),
                "confirmed": bool(body.get("confirmed", False)),
            }
        )
    )
    return await dispatch_response(request, dto, etag_path=("entry", "row_version"))


async def _config_lock_entry(request: Request, *, lock: bool) -> Response:
    body = await json_body(request, allow_empty=True)
    expected = body.get("expected_row_version") or parse_if_match(
        request.headers.get("if-match"), required=False
    )
    scope_map = settings_scope_json(request.path_params["scope"])
    scope_id = opt_uuid(scope_map.get("scope_id"), "scope")
    level = cast("Literal['instance', 'workspace', 'project', 'plan', 'run', 'host']", scope_map["level"])
    reason = str(body.get("reason", ""))
    confirmed = bool(body.get("confirmed", False))
    dto: object = (
        LockValue(
            scope=LockValueScope(level=level, scope_id=scope_id),
            key=request.path_params["key"],
            expected_row_version=expected,
            reason=reason,
            confirmed=confirmed,
        )
        if lock
        else UnlockValue(
            scope=UnlockValueScope(level=level, scope_id=scope_id),
            key=request.path_params["key"],
            expected_row_version=expected,
            reason=reason,
            confirmed=confirmed,
        )
    )
    return await dispatch_response(request, dto, etag_path=("entry", "row_version"))


def _parse_resource_kind(raw: str | None, *, default: ResourceKind | None = None) -> ResourceKind:
    if raw is None or not raw.strip():
        if default is not None:
            return default
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "kind is required", details={"field": "kind"})
    try:
        return ResourceKind(raw.strip())
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid extension resource kind {raw!r}",
            details={"field": "kind"},
        ) from None


async def _list_extensions_resources(request: Request) -> Response:
    _ = request_auth_basis(request)
    kind_raw = request.query_params.get("kind")
    builtin = load_builtin_resources(builtin_resources_root())
    items: list[dict[str, Any]] = []
    target_kinds = [_parse_resource_kind(kind_raw)] if kind_raw else list(ResourceKind)
    for kind in target_kinds:
        group = {
            ResourceKind.AGENT_PROFILE: builtin.agent_profiles,
            ResourceKind.WORKFLOW: builtin.workflows,
            ResourceKind.SKILL: builtin.skills,
            ResourceKind.PLAN_TEMPLATE: builtin.plan_templates,
        }.get(kind, {})
        for key in sorted(group):
            view = builtin_resource_view(kind, key, include_bodies=False)
            if view is not None:
                items.append(extension_summary(view))
    return JSONResponse({"items": items, "next_cursor": None}, status_code=200)


async def _resolve_extension_resource(request: Request) -> Response:
    _ = request_auth_basis(request)
    q = request.query_params
    kind = _parse_resource_kind(q.get("kind"), default=ResourceKind.PLAN_TEMPLATE)
    key = (q.get("key") or "").strip()
    view = builtin_resource_view(kind, key, include_bodies=True)
    if view is None:
        raise NotFound(
            ErrorCode.NOT_FOUND,
            f"Extension resource {kind.value}:{key} not found",
            details={"kind": kind.value, "key": key},
        )
    chosen = view.to_json()
    return JSONResponse(
        {"chosen": chosen, "candidates": [extension_summary(view)], "diagnostics": []},
        status_code=200,
    )


async def _empty_policy_intents(request: Request) -> Response:
    _ = request_auth_basis(request)
    return JSONResponse({"items": [], "next": None}, status_code=200)


def build_settings_extension_routes(_app: App) -> tuple[AsgiRoute, ...]:
    """Construct configuration settings, extension resolution, and policy intent routes."""
    return (
        AsgiRoute("/api/v1/config/explain", _config_explain, methods=("GET",), name="web_config_explain"),
        AsgiRoute(
            "/api/v1/config/effective", _config_effective, methods=("GET",), name="web_config_effective"
        ),
        AsgiRoute("/api/v1/config/schema", _config_schema, methods=("GET",), name="web_config_schema"),
        AsgiRoute("/api/v1/config/entries", _config_entries, methods=("GET",), name="web_config_entries"),
        AsgiRoute("/api/v1/config/export", _config_export, methods=("GET",), name="web_config_export"),
        AsgiRoute("/api/v1/config/history", _config_history, methods=("GET",), name="web_config_history"),
        AsgiRoute("/api/v1/config/import", _config_import, methods=("POST",), name="web_config_import"),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}",
            _config_set_entry,
            methods=("PUT",),
            name="web_config_set_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}",
            _config_remove_entry,
            methods=("DELETE",),
            name="web_config_remove_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}/unset",
            _config_unset_entry,
            methods=("POST",),
            name="web_config_unset_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}/lock",
            partial(_config_lock_entry, lock=True),
            methods=("POST",),
            name="web_config_lock_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}/unlock",
            partial(_config_lock_entry, lock=False),
            methods=("POST",),
            name="web_config_unlock_entry",
        ),
        AsgiRoute(
            "/api/v1/extensions/resources",
            _list_extensions_resources,
            methods=("GET",),
            name="web_ext_resources",
        ),
        AsgiRoute(
            "/api/v1/extensions/resolve",
            _resolve_extension_resource,
            methods=("GET",),
            name="web_ext_resolve",
        ),
        AsgiRoute(
            "/api/v1/policy/intents",
            _empty_policy_intents,
            methods=("GET",),
            name="web_policy_intents",
        ),
    )
