"""Starlette/Uvicorn ASGI composition around the synchronous planner application bus."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any, cast

from planner.application_bus.client import EmbeddedClient, QueryMeta
from planner.bootstrap.composition import App
from planner.bootstrap.lifecycle import parse_bind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import error_for
from planner.kernel.ids import WorkspaceId
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import Surface
from planner.modules.access.public import RbacAuthorizer
from planner.platform.config.bootstrap import WebAuthConfig
from planner.platform.logging.redaction import Redactor
from planner.platform.schema.registry import SchemaRegistry

from . import openapi
from ._asgi import (
    AsgiRoute,
    JSONResponse,
    MiddlewareSpec,
    Request,
    Response,
    build_asgi_app,
    run_in_threadpool,
    serve_uvicorn,
)
from .auth import request_auth_basis, require_worker_token, uvicorn_proxy_config, validate_web_auth_bind
from .errors import problem_response
from .etag import encode_etag, parse_if_match, parse_if_none_match
from .health import Health
from .middleware import BodyPolicy, HTTPBoundary
from .request_context import RequestContext, request_meta
from .routes import (
    BLOB_BODY_POLICIES,
    CORE_ROUTES,
    PROJECT_HOOK_BODY_POLICIES,
    WEB_BODY_POLICIES,
    WORKER_BODY_POLICIES,
    build_blob_routes,
    build_project_hook_routes,
    build_web_routes,
    build_worker_routes,
)
from .routing import HostMetadataFactory, Route, RouteTable, build_route_table
from .sse import EventWakeups, WorkspaceEvents
from .stage_mcp import STAGE_MCP_BODY_POLICIES, build_stage_mcp_routes

__all__ = [
    "build_routes",
    "call_bus",
    "create_app",
    "serve_asgi",
]


def _request_client(request: Request, host_metadata: HostMetadataFactory | None = None) -> EmbeddedClient:
    core: App = request.app.state.core
    basis = request_auth_basis(request)
    client = core.client(actor=basis.actor, surface=Surface.API)
    if not isinstance(client, EmbeddedClient):
        raise TypeError("HTTP API requires an embedded control-plane client")
    return client.for_request(request_meta(request, host_metadata=host_metadata), auth_basis=basis)


async def call_bus(
    request: Request,
    dto: object,
    *,
    command: bool = False,
    host_metadata: HostMetadataFactory | None = None,
) -> object:
    """Invoke the synchronous application bus off the event loop."""
    client = _request_client(request, host_metadata)
    if command:
        return await run_in_threadpool(client.dispatch, dto)
    return await run_in_threadpool(client.ask, dto)


async def call_bus_with_meta(
    request: Request,
    dto: object,
    *,
    host_metadata: HostMetadataFactory | None = None,
) -> tuple[object, bool]:
    client = _request_client(request, host_metadata)
    return await run_in_threadpool(client.dispatch_with_meta, dto)


async def call_bus_query(
    request: Request,
    dto: object,
    *,
    host_metadata: HostMetadataFactory | None = None,
) -> tuple[object, QueryMeta]:
    client = _request_client(request, host_metadata)
    return await run_in_threadpool(client.ask_with_meta, dto)


def _decode_json_body(raw: bytes, *, allow_empty: bool) -> Mapping[str, Any]:
    if not raw:
        if allow_empty:
            return {}
        raise error_for(ErrorCode.SCHEMA_INVALID, "Request body is required")
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise error_for(ErrorCode.SCHEMA_INVALID, "Invalid JSON request body") from None
    if not isinstance(parsed, dict):
        raise error_for(ErrorCode.SCHEMA_INVALID, "Request body must be a JSON object")
    return cast("Mapping[str, Any]", parsed)


def _etag_value(payload: Mapping[str, Any], field_name: str | None) -> str | None:
    if field_name is None:
        return None
    raw = payload.get(field_name)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return encode_etag(raw)
    if isinstance(raw, str) and raw:
        return encode_etag(raw)
    return None


def _make_route_handler(route: Route, schemas: SchemaRegistry) -> Callable[[Request], Any]:
    async def endpoint(request: Request) -> Response:
        basis = request_auth_basis(request)
        if route.require_worker:
            require_worker_token(basis)
        raw_body = await request.body() if route.body != "none" else b""
        body: Mapping[str, Any] = (
            _decode_json_body(raw_body, allow_empty=route.method in {"POST", "DELETE"})
            if route.body != "none"
            else {}
        )
        version: int | None = None
        if route.if_match_to is not None:
            raw_if_match = request.headers.get("if-match")
            in_body = route.if_match_to in body
            required = route.requires_if_match(schemas) and not in_body
            version = parse_if_match(raw_if_match, required=required)
        inm = parse_if_none_match(request.headers.get("if-none-match")) if route.method == "GET" else None
        query_map = dict(request.query_params.items())
        dto = route.bind(
            body,
            request.path_params,
            query_map,
            actor=basis.actor,
            schemas=schemas,
            version=version,
        )
        headers: dict[str, str] = {}
        if route.command is not None:
            result, replayed = await call_bus_with_meta(request, dto, host_metadata=route.host_metadata)
            if replayed:
                headers["Idempotency-Replayed"] = "true"
        else:
            result, qmeta = await call_bus_query(request, dto, host_metadata=route.host_metadata)
            if qmeta.events_cursor is not None:
                headers["Planner-Events-Cursor"] = str(qmeta.events_cursor)
        payload = cast("Mapping[str, Any]", cast("Any", result).to_json())
        etag = _etag_value(payload, route.etag_from)
        if etag is not None:
            headers["ETag"] = etag
            if inm is not None and (inm == "*" or inm == etag):
                return Response(status_code=304, headers=headers)
        return JSONResponse(payload, status_code=route.success_status, headers=headers)

    return endpoint


def build_routes(table: RouteTable, schemas: SchemaRegistry) -> tuple[AsgiRoute, ...]:
    """Bind every declarative ``Route`` in ``table`` to an ASGI route."""
    return tuple(
        AsgiRoute(
            route.path,
            _make_route_handler(route, schemas),
            methods=(route.method,),
            name=route.effective_operation_id,
        )
        for route in table.describe()
    )


async def _http_error(request: Request, error: Exception) -> Response:
    status = int(getattr(error, "status_code", 500))
    code = ErrorCode.NOT_FOUND if status == 404 else ErrorCode.SCHEMA_INVALID
    message = "Route not found" if status == 404 else "Method not allowed"
    extra_headers = getattr(error, "headers", None)
    headers_map = cast("Mapping[str, str]", extra_headers) if isinstance(extra_headers, Mapping) else None
    return problem_response(
        request,
        error_for(code, message),
        status_override=status,
        extra_headers=headers_map,
    )


@asynccontextmanager
async def _event_wakeups(listener: EventWakeups | None, events: WorkspaceEvents) -> AsyncGenerator[None]:
    if listener is None:
        yield
        return
    loop = asyncio.get_running_loop()

    def wake(workspace: WorkspaceId) -> None:
        loop.call_soon_threadsafe(events.notify, workspace)

    def wake_access() -> None:
        loop.call_soon_threadsafe(events.notify_access_changed)

    set_access = getattr(listener, "set_access_change_callback", None)
    if callable(set_access):
        set_access(wake_access)
    listener.start(wake)
    events.set_listener_attached(True)
    try:
        yield
    finally:
        events.set_listener_attached(False)
        await run_in_threadpool(listener.stop)
        if callable(set_access):
            set_access(None)


def create_app(  # noqa: PLR0913 -- explicit composition root inputs
    app: App,
    *,
    settings: Mapping[str, JsonValue] | None = None,
    routes: Sequence[AsgiRoute] = (),
    body_policies: Sequence[BodyPolicy] = (),
    route_table: RouteTable | None = None,
    schema_check: Callable[[], ErrorCode | None] | None = None,
    background_enabled: bool = True,
    redactor: Redactor | None = None,
    event_listener: EventWakeups | None = None,
    web_auth: WebAuthConfig | None = None,
    force_fallback: bool = False,
) -> Any:
    """Create the ASGI HTTP API application around a composed planner ``App``."""
    effective_web_auth = web_auth if web_auth is not None else app.web_auth
    values: dict[str, JsonValue] = dict(settings or {})
    effective_schema_check = schema_check if schema_check is not None else app.schema_check
    health = Health(effective_schema_check, background_enabled=background_enabled)
    effective_redactor = redactor or app.redactor or Redactor()
    events = WorkspaceEvents(app, values, RbacAuthorizer(app.clock))
    listener = event_listener if event_listener is not None else app.event_wakeups

    table = route_table if route_table is not None else build_route_table(CORE_ROUTES)
    table_routes = build_routes(table, app.schemas)
    table_policies = tuple(
        BodyPolicy(
            r.method,
            r.path,
            r.body_limit_key,
            "application/merge-patch+json"
            if r.body == "merge_patch"
            else "application/json"
            if r.body == "json"
            else None,
            allow_empty_body=r.method in {"POST", "DELETE"} and r.body != "none",
        )
        for r in table.describe()
    )
    all_policies = (
        *body_policies,
        *BLOB_BODY_POLICIES,
        *STAGE_MCP_BODY_POLICIES,
        *WORKER_BODY_POLICIES,
        *PROJECT_HOOK_BODY_POLICIES,
        *WEB_BODY_POLICIES,
        *table_policies,
    )

    mounted: list[AsgiRoute] = [
        AsgiRoute("/health/live", health.live, methods=("GET",), name="health_live"),
        AsgiRoute("/health/ready", health.ready, methods=("GET",), name="health_ready"),
        AsgiRoute("/api/v1/openapi.json", openapi.endpoint, methods=("GET",), name="get_openapi"),
        AsgiRoute("/api/v1/events", events.endpoint, methods=("GET",), name="stream_workspace_events"),
        AsgiRoute(
            "/api/v1/projects/{project_id}/events/stream",
            events.project_endpoint,
            methods=("GET",),
            name="stream_project_events",
        ),
        *build_blob_routes(app),
        *build_stage_mcp_routes(app),
        *build_worker_routes(app),
        *build_project_hook_routes(app),
        *build_web_routes(app),
        *table_routes,
        *routes,
    ]

    @asynccontextmanager
    async def lifespan(_api: Any) -> AsyncGenerator[None]:
        async with _event_wakeups(listener, events):
            yield

    middleware = (
        MiddlewareSpec(RequestContext, kwargs={"redactor": effective_redactor}),
        MiddlewareSpec(
            HTTPBoundary,
            kwargs={
                "core": app,
                "settings": values,
                "health": health,
                "policies": all_policies,
                "web_auth": effective_web_auth,
            },
        ),
    )
    asgi_app = build_asgi_app(
        routes=mounted,
        middleware=middleware,
        http_exception_handler=_http_error,
        lifespan=lifespan,
        force_fallback=force_fallback,
    )
    asgi_app.state.core = app
    asgi_app.state.clock = app.clock
    asgi_app.state.health = health
    asgi_app.state.events = events
    asgi_app.state.settings = values
    asgi_app.state.web_auth = effective_web_auth
    return asgi_app


def serve_asgi(
    app: App,
    *,
    bind: str = "127.0.0.1:8765",
    settings: Mapping[str, JsonValue] | None = None,
    web_auth: WebAuthConfig | None = None,
    background_enabled: bool = True,
) -> None:
    """Validate bind security constraints and serve the planner HTTP API via Uvicorn."""
    effective_web_auth = web_auth if web_auth is not None else app.web_auth
    validate_web_auth_bind(bind, effective_web_auth)
    host, port = parse_bind(bind)
    proxy_headers, forwarded_allow_ips = uvicorn_proxy_config(effective_web_auth, settings)
    merged: dict[str, JsonValue] = {"api.bind": bind, **(dict(settings) if settings else {})}
    asgi_app = create_app(
        app,
        settings=merged,
        web_auth=effective_web_auth,
        background_enabled=background_enabled,
    )
    with suppress(KeyboardInterrupt):
        serve_uvicorn(
            asgi_app,
            host=host,
            port=port,
            proxy_headers=proxy_headers,
            forwarded_allow_ips=forwarded_allow_ips,
        )
