"""Outermost ASGI request context middleware: request ID, error translation, security headers."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import cast
from uuid import UUID

from planner.application_bus.client import new_request_id
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PlannerError, error_for
from planner.kernel.ids import HostId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.platform.logging.envelope import bind
from planner.platform.logging.logger import get_logger
from planner.platform.logging.redaction import Redactor
from planner.platform.system_clock import SystemClock
from planner.platform.system_ids import Uuid7Generator

from ._asgi import ASGIApp, Message, Receive, Request, Scope, Send
from .errors import problem_response

__all__ = ["RequestContext", "request_meta"]

_LOG = get_logger("entrypoints.api")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
)


def request_meta(
    request: Request,
    *,
    host_metadata: Callable[[RequestMeta, HostId], RequestMeta] | None = None,
) -> RequestMeta:
    """Build ``RequestMeta`` from the authenticated HTTP request state."""
    request_id = str(getattr(request.state, "request_id", ""))
    if not request_id:
        request_id = new_request_id(Uuid7Generator(SystemClock()))
    idem_keys = request.headers.getlist("idempotency-key")
    idem = idem_keys[0] if len(idem_keys) == 1 else None
    deadline = cast("datetime | None", getattr(request.state, "idempotency_deadline", None))
    clock = getattr(getattr(request.app, "state", None), "clock", None) or SystemClock()
    client_label = request.headers.get("planner-client-version") or "http"
    meta = RequestMeta(
        request_id=request_id,
        surface=Surface.API,
        idempotency_key=idem,
        received_at=clock.now(),
        client=f"api/{client_label}",
        idempotency_deadline=deadline,
    )
    if host_metadata is not None:
        raw_host = request.headers.get("planner-host-id")
        if raw_host is not None:
            try:
                host_id = HostId(UUID(raw_host))
            except ValueError:
                raise error_for(ErrorCode.SCHEMA_INVALID, "Invalid Planner-Host-Id") from None
            meta = host_metadata(meta, host_id)
    return meta


class RequestContext:
    """Outermost middleware binding request_id, redactor, CORS echo, and Problem responses."""

    def __init__(self, app: ASGIApp, redactor: Redactor | None = None) -> None:
        self.app = app
        self._redactor = redactor or Redactor()
        self._clock = SystemClock()
        self._ids = Uuid7Generator(self._clock)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        raw_ids = request.headers.getlist("x-request-id")
        if len(raw_ids) == 1 and _REQUEST_ID_RE.fullmatch(raw_ids[0]):
            req_id = raw_ids[0]
        else:
            req_id = new_request_id(self._ids)
        request.state.request_id = req_id
        request.state.redactor = self._redactor
        started = False

        async def _send(message: Message) -> None:
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
                headers = list(cast("list[tuple[bytes, bytes]]", message.get("headers", [])))
                existing = {k.lower() for k, _ in headers}
                headers.append((b"x-request-id", req_id.encode("latin-1")))
                core = getattr(getattr(request.app, "state", None), "core", None)
                instance_id = getattr(core, "instance_id", None)
                if instance_id is not None and b"planner-instance-id" not in existing:
                    headers.append((b"planner-instance-id", str(instance_id).encode("latin-1")))
                for name, value in _SECURITY_HEADERS:
                    if name not in existing:
                        headers.append((name, value))
                cors_origin = getattr(request.state, "cors_origin", None)
                if isinstance(cors_origin, str) and cors_origin:
                    headers.append((b"access-control-allow-origin", cors_origin.encode("latin-1")))
                    headers.append((b"vary", b"Origin"))
                message = {**message, "headers": headers}
            await send(message)

        with bind(request_id=req_id, surface=Surface.API.value):
            try:
                await self.app(scope, receive, _send)
            except PlannerError as err:
                if started:
                    return
                resp = problem_response(request, err)
                await resp(scope, receive, _send)
            except Exception as exc:  # noqa: BLE001 -- never leak unhandled stack traces over HTTP
                _LOG.error("api.unhandled_error", exc=exc, path=str(scope.get("path", "")))
                if started:
                    return
                resp = problem_response(request, exc)
                await resp(scope, receive, _send)
