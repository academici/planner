"""Standalone HTTP implementation of ``PlannerClient`` for CLI and SDK.

Works with Python's standard library (``http.client`` / ``ssl``) in minimal environments and
supports ``httpx.Client`` or custom injected transports when provided. Any server or transport
unavailability fails closed with ``BackendUnavailable(ErrorCode.BACKEND_UNAVAILABLE)`` and never
falls back to local embedded execution.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import random
import re
import ssl
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any, BinaryIO, Protocol, cast, override
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID

from planner import __version__
from planner.application_bus.client import PlannerClient, QueryMeta, StagedBlobRef
from planner.application_bus.registry import IdempotencyMode
from planner.entrypoints.api.etag import encode_etag
from planner.entrypoints.api.routes.core import CORE_ROUTES
from planner.entrypoints.api.routing import Route, RouteTable, build_route_table, encode_scope
from planner.kernel.clock import Monotonic
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    BackendUnavailable,
    InternalError,
    PlannerError,
    ValidationFailed,
    error_for,
)
from planner.kernel.events import EventEnvelope
from planner.kernel.ids import FileVersionId, ProjectId, WorkspaceId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.platform.config.bootstrap import BootstrapConfig
from planner.platform.config.secrets import SecretRef, SecretValue
from planner.platform.logging.redaction import Redactor
from planner.platform.schema.registry import SchemaRegistry
from planner.platform.system_clock import SystemClock, SystemMonotonic
from planner.platform.system_ids import Uuid7Generator

from ._secrets import http_credential

__all__ = [
    "HttpPlannerClient",
    "HttpTransport",
    "RawHttpResponse",
    "open_http_client",
]

_IDEMPOTENCY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_RETRY_STATUSES = frozenset({502, 503, 504})
_NO_RETRY_CODES = frozenset({ErrorCode.VERSION_CONFLICT, ErrorCode.CLIENT_TOO_OLD})
_OCTETS = "application/octet-stream"
_BLOCK_BYTES = 1 << 16
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True, slots=True)
class RawHttpResponse:
    """Minimal transport-agnostic HTTP response container."""

    status_code: int
    headers: Mapping[str, str]
    header_list: tuple[tuple[str, str], ...]
    body: bytes

    def get_header(self, name: str, default: str | None = None) -> str | None:
        target = name.lower()
        for key, value in self.header_list:
            if key.lower() == target:
                return value
        return self.headers.get(target, default)

    def get_header_list(self, name: str) -> list[str]:
        target = name.lower()
        return [value for key, value in self.header_list if key.lower() == target]

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class HttpTransport(Protocol):
    """Low-level synchronous HTTP request transport."""

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> RawHttpResponse: ...

    def close(self) -> None: ...


class StdlibHttpTransport:
    """Zero-dependency HTTP/HTTPS transport built on ``http.client`` (no redirects)."""

    def __init__(self, *, verify: ssl.SSLContext | bool = True) -> None:
        self._verify = verify

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> RawHttpResponse:
        parsed = urlsplit(url)
        host = parsed.hostname
        if not host:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Invalid HTTP API endpoint")
        port = parsed.port
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        conn: http.client.HTTPConnection
        if parsed.scheme == "https":
            context: ssl.SSLContext
            if isinstance(self._verify, ssl.SSLContext):
                context = self._verify
            elif self._verify:
                context = ssl.create_default_context()
            else:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(host, port=port, timeout=timeout, context=context)
        elif parsed.scheme == "http":
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        else:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Unsupported HTTP endpoint scheme")

        try:
            conn.request(method.upper(), target, body=body, headers=dict(headers))
            resp = conn.getresponse()
            raw_headers = tuple((k.lower(), v) for k, v in resp.getheaders())
            merged = dict(raw_headers)
            raw_body = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw_body) > _MAX_RESPONSE_BYTES:
                raise BackendUnavailable(
                    ErrorCode.BACKEND_UNAVAILABLE,
                    "HTTP response exceeds maximum allowed size",
                    details={"reason": "response_too_large", "limit": _MAX_RESPONSE_BYTES},
                    retryable=False,
                )
            return RawHttpResponse(
                status_code=int(resp.status),
                headers=merged,
                header_list=raw_headers,
                body=raw_body,
            )
        except (OSError, TimeoutError, http.client.HTTPException, ssl.SSLError) as exc:
            raise BackendUnavailable(
                ErrorCode.BACKEND_UNAVAILABLE,
                "HTTP backend unavailable",
                details={"reason": "http_transport", "error_type": type(exc).__name__},
                retryable=True,
            ) from exc
        finally:
            with suppress(OSError, http.client.HTTPException):
                conn.close()

    def close(self) -> None:
        return None


@cache
def _default_routes() -> RouteTable:
    return build_route_table(CORE_ROUTES)


def _transport_error(*, retryable: bool = True) -> BackendUnavailable:
    return BackendUnavailable(
        ErrorCode.BACKEND_UNAVAILABLE,
        "HTTP backend unavailable",
        details={"reason": "http_transport"},
        retryable=retryable,
    )


def _problem(response: RawHttpResponse, redactor: Redactor) -> PlannerError:
    content_type = (response.get_header("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type == "application/problem+json":
        try:
            raw: object = response.json()
            if isinstance(raw, dict):
                problem = cast("JsonObject", raw)
                code = ErrorCode(str(problem["code"]))
                message = problem.get("detail", problem.get("message"))
                details = redactor.document(problem.get("details", {}))
                retryable = problem.get("retryable")
                return error_for(
                    code,
                    redactor.text(message) if isinstance(message, str) else "HTTP request failed",
                    details=cast(
                        "Mapping[str, JsonValue] | None",
                        details if isinstance(details, dict) else None,
                    ),
                    retryable=(
                        False
                        if 400 <= response.status_code < 500
                        else retryable
                        if type(retryable) is bool
                        else None
                    ),
                )
        except (ValueError, TypeError, KeyError):
            pass
    if response.status_code in _RETRY_STATUSES:
        return _transport_error(retryable=True)
    return InternalError(
        ErrorCode.INTERNAL_ERROR,
        "Invalid HTTP error response",
        details={"status": response.status_code},
    )


def _idempotency_key(
    mode: IdempotencyMode,
    supplied: str | None,
    *,
    retry: bool,
    generate: Callable[[], str],
) -> str | None:
    if mode is IdempotencyMode.FORBIDDEN:
        if supplied is not None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "Operation forbids an idempotency key",
                details={"reason": "not_idempotent"},
            )
        return None
    if supplied is None and (retry or mode is IdempotencyMode.REQUIRED):
        return generate()
    if supplied is not None and _IDEMPOTENCY_RE.fullmatch(supplied) is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid idempotency key")
    return supplied


def _member(fields: Mapping[str, Any], name: str) -> Any:
    value: Any = fields
    for part in name.split("."):
        value = cast("Mapping[str, Any]", value).get(part) if isinstance(value, Mapping) else None
    return value


def _pop_member(fields: dict[str, Any], name: str) -> Any:
    root, _, nested = name.partition(".")
    if not nested:
        return fields.pop(root, None)
    child = dict(cast("Mapping[str, Any]", fields[root]))
    fields[root] = child
    return _pop_member(child, nested)


def _wire_value(value: Any, field_name: str) -> str:
    if field_name == "scope" and isinstance(value, dict):
        return encode_scope(cast("dict[str, Any]", value))
    if isinstance(value, dict):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) in (str, int, float):
        return str(value)
    raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Unsupported HTTP parameter")


def _query_parameters(route: Route, fields: Mapping[str, Any]) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = []
    mapped: set[str] = set()
    for name, target in route.query_params.items():
        if target in mapped:
            continue
        mapped.add(target)
        value = _member(fields, target)
        if value is None:
            continue
        if isinstance(value, list):
            encoded = [_wire_value(item, target) for item in cast("list[Any]", value)]
            params.extend((name, item) for item in encoded)
        else:
            params.append((name, _wire_value(value, target)))
    return params


def _matches_body(route: Route, fields: Mapping[str, Any]) -> bool:
    if route.bus_name == "planning.save_draft":
        body_field = {"PUT": "document", "PATCH": "merge_patch", "POST": "changes"}.get(route.method)
        return body_field is not None and fields.get(body_field) is not None
    return True


def _select_route(routes: tuple[Route, ...], fields: Mapping[str, Any]) -> Route:
    for route in routes:
        if _matches_body(route, fields) and all(
            _member(fields, field_name) is not None for field_name in route.path_params.values()
        ):
            return route
    raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "DTO has no matching HTTP route")


def _parse_sse_frames(raw_text: str, workspace_id: WorkspaceId) -> list[EventEnvelope]:
    events: list[EventEnvelope] = []
    event_id: str | None = None
    event_type: str | None = None
    data_lines: list[str] = []

    def flush() -> None:
        nonlocal event_id, event_type, data_lines
        if not data_lines:
            event_id = None
            event_type = None
            return
        payload_text = "\n".join(data_lines)
        data_lines = []
        try:
            doc = json.loads(payload_text)
        except ValueError:
            event_id = None
            event_type = None
            return
        if isinstance(doc, dict):
            parsed = cast("dict[str, Any]", doc)
            if "workspace_id" not in parsed:
                parsed["workspace_id"] = str(workspace_id)
            if event_id is not None and "workspace_seq" not in parsed and event_id.isdigit():
                parsed["workspace_seq"] = int(event_id)
            if event_type is not None and "type" not in parsed:
                parsed["type"] = event_type
            with suppress(ValueError, KeyError, TypeError):
                events.append(EventEnvelope.from_json(parsed))
        event_id = None
        event_type = None

    for line in raw_text.splitlines():
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        field_name, sep, value = line.partition(":")
        if not sep:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field_name == "id":
            event_id = value
        elif field_name == "event":
            event_type = value
        elif field_name == "data":
            data_lines.append(value)
    flush()
    return events


class HttpPlannerClient(PlannerClient):
    """Synchronous HTTP implementation of ``PlannerClient``."""

    def __init__(  # noqa: PLR0913 -- explicit transport, TLS, retry, and identity configuration
        self,
        base_url: str,
        token: SecretValue,
        routes: RouteTable | Callable[[type[object]], RouteTable] | None = None,
        *,
        timeout_seconds: float = 30.0,
        max_attempts: int = 4,
        verify: ssl.SSLContext | bool = True,
        allow_insecure_http: bool = False,
        expected_instance_id: UUID | None = None,
        host_id: UUID | None = None,
        run_scope_id: UUID | None = None,
        transport: HttpTransport | None = None,
        clock: Monotonic | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        redactor: Redactor | None = None,
    ) -> None:
        if max_attempts < 1 or timeout_seconds <= 0:
            raise ValueError("Invalid HTTP client limits")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Invalid HTTP API endpoint")
        if (
            parsed.scheme == "http"
            and not allow_insecure_http
            and parsed.hostname.lower() not in _LOOPBACK_HOSTS
        ):
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Plaintext http:// is only allowed for loopback endpoints unless explicitly opted in",
            )
        self._base_url = base_url.rstrip("/").removesuffix("/api/v1")
        self._netloc = parsed.netloc
        self._token = token
        self._routes = _default_routes() if routes is None else routes
        self._timeout = timeout_seconds
        self._attempts = max_attempts
        self._expected_instance_id = expected_instance_id
        self._host_id = host_id
        self._run_scope_id = run_scope_id
        self._clock = clock if clock is not None else SystemMonotonic()
        self._sleeper = sleeper
        self._redactor = redactor if redactor is not None else Redactor()
        self._redactor.register_secret(token.reveal())
        self._ids = Uuid7Generator(SystemClock())
        self._owns_transport = transport is None
        self._transport: HttpTransport = (
            transport if transport is not None else StdlibHttpTransport(verify=verify)
        )
        self._receipt_deadline: datetime | None = None

    def bind_host(self, host_id: UUID) -> None:
        self._host_id = host_id

    def close(self) -> None:
        if self._owns_transport:
            self._transport.close()

    @override
    def new_idempotency_key(self) -> str:
        return "idem_" + self._ids.new_id().hex

    def _base_headers(self, *, accept: str = "application/json") -> dict[str, str]:
        headers = {
            "Host": self._netloc,
            "Authorization": f"Bearer {self._token.reveal()}",
            "Accept": accept,
            "Planner-Client-Version": __version__,
            "X-Request-Id": f"req_{self._ids.new_id().hex}",
        }
        if self._expected_instance_id is not None:
            headers["Planner-Instance-Id"] = str(self._expected_instance_id)
        if self._host_id is not None:
            headers["Planner-Host-Id"] = str(self._host_id)
        return headers

    def _send(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        params: list[tuple[str, str]] | None = None,
        body: bytes | None = None,
        retry: bool = True,
    ) -> RawHttpResponse:
        url = self._base_url + path
        if params:
            url = f"{url}?{urlencode(params, doseq=True)}"
        attempts = self._attempts if retry else 1
        for attempt in range(attempts):
            try:
                response = self._transport.send(
                    method,
                    url,
                    headers=headers,
                    body=body,
                    timeout=self._timeout,
                )
            except BackendUnavailable as exc:
                if not retry or attempt == attempts - 1 or not exc.retryable:
                    raise
                self._sleeper(min(2.0, 0.1 * (2**attempt) * random.uniform(0.75, 1.25)))
                continue

            if 300 <= response.status_code < 400:
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID,
                    "HTTP client refuses redirects",
                    details={"status": response.status_code},
                )
            if self._expected_instance_id is not None:
                echoed = response.get_header_list("planner-instance-id")
                if echoed != [str(self._expected_instance_id)]:
                    raise ValidationFailed(
                        ErrorCode.CONFIG_INVALID,
                        "Backend instance_id missing or differs from the expected instance_id",
                        details={
                            "expected": str(self._expected_instance_id),
                            "actual": echoed[0] if echoed else None,
                        },
                    )
            if 200 <= response.status_code < 300:
                return response

            err = _problem(response, self._redactor)
            should_retry = (
                retry
                and err.code not in _NO_RETRY_CODES
                and response.status_code >= 500
                and (response.status_code in _RETRY_STATUSES or err.retryable)
            )
            if not should_retry or attempt == attempts - 1:
                raise err
            self._sleeper(min(2.0, 0.1 * (2**attempt) * random.uniform(0.75, 1.25)))

        raise _transport_error(retryable=False)

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: Mapping[str, Any] | None = None,
        retry: bool = False,
        accept: str = "application/json",
        idempotency_key: str | None = None,
    ) -> tuple[int, object, RawHttpResponse]:
        """Perform a raw JSON HTTP call against the pinned server."""
        headers = self._base_headers(accept=accept)
        if idempotency_key is not None:
            if _IDEMPOTENCY_RE.fullmatch(idempotency_key) is None:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid idempotency key")
            headers["Idempotency-Key"] = idempotency_key
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(dict(body), separators=(",", ":")).encode("utf-8")
            headers["Content-Length"] = str(len(raw_body))
        response = self._send(method, path, headers=headers, params=params, body=raw_body, retry=retry)
        parsed: object = response.json() if response.body else {}
        return response.status_code, parsed, response

    def health_ready(self) -> JsonObject:
        """Query ``GET /health/ready`` without falling back on unavailability."""
        _, parsed, _ = self.request_json("GET", "/health/ready", retry=False)
        if not isinstance(parsed, dict):
            raise InternalError(ErrorCode.INTERNAL_ERROR, "Invalid /health/ready response")
        return cast("JsonObject", parsed)

    def _resolve_route(
        self, dto: object, *, command: bool, key: str | None
    ) -> tuple[Route, dict[str, Any], str | None]:
        table = self._routes(type(dto)) if callable(self._routes) else self._routes
        aliases: tuple[Route, ...] = tuple(
            entry for entry in table.describe() if (entry.command or entry.query) is type(dto)
        )
        if len(aliases) == 0:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"Operation {type(dto).__name__} has no HTTP route in RouteTable",
                details={"dto": type(dto).__name__},
            )
        fields = dict[str, Any](cast("Any", dto).to_json())
        route = aliases[0] if len(aliases) == 1 else _select_route(aliases, fields)
        if command != (route.command is not None):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "DTO does not match the client operation")
        effective_key = _idempotency_key(
            route.idempotency,
            key,
            retry=self._attempts > 1,
            generate=self.new_idempotency_key,
        )
        return route, fields, effective_key

    def _send_dto(
        self,
        dto: object,
        *,
        command: bool,
        key: str | None = None,
        safe_until: datetime | None = None,
    ) -> tuple[object, RawHttpResponse]:
        route, fields, effective_key = self._resolve_route(dto, command=command, key=key)
        path = route.path
        for param, field_name in route.path_params.items():
            value = _pop_member(fields, field_name)
            path = path.replace("{" + param + "}", quote(_wire_value(value, field_name), safe=""))
        for param in route.path_guards:
            if self._run_scope_id is None:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "An explicit run scope is required")
            path = path.replace("{" + param + "}", str(self._run_scope_id))

        headers = self._base_headers(accept="application/json")
        if effective_key is not None:
            headers["Idempotency-Key"] = effective_key
        if safe_until is not None:
            headers["Planner-Idempotency-Deadline"] = safe_until.astimezone(UTC).isoformat()
        if route.if_match_to is not None:
            version_val = fields.pop(route.if_match_to, None)
            if version_val is not None:
                headers["If-Match"] = encode_etag(version_val)
            elif route.requires_if_match(SchemaRegistry.load_default()):
                fields[route.if_match_to] = version_val

        params = _query_parameters(route, fields)
        raw_body: bytes | None = None
        if route.body != "none":
            headers["Content-Type"] = (
                "application/merge-patch+json" if route.body == "merge_patch" else "application/json"
            )
            payload_obj = fields
            if route.body == "merge_patch" and "merge_patch" in fields:
                payload_obj = cast("dict[str, Any]", fields["merge_patch"])
            elif route.method == "PUT" and "document" in fields:
                payload_obj = cast("dict[str, Any]", fields["document"])
            raw_body = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
            headers["Content-Length"] = str(len(raw_body))

        response = self._send(
            route.method,
            path,
            headers=headers,
            params=params,
            body=raw_body,
            retry=(not command and route.method == "GET") or effective_key is not None,
        )
        try:
            decoded = route.result_type.from_json(response.json())
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise InternalError(ErrorCode.INTERNAL_ERROR, "Invalid HTTP result") from exc

        retention = response.get_header("planner-idempotency-retention-seconds")
        server_time = response.get_header("planner-server-time")
        if retention and retention.isdigit() and server_time:
            with suppress(ValueError):
                observed = datetime.fromisoformat(server_time)
                if observed.tzinfo is not None:
                    self._receipt_deadline = observed.astimezone(UTC) + timedelta(seconds=int(retention))
        return decoded, response

    @override
    def dispatch(self, command: object, *, idempotency_key: str | None = None) -> object:
        return self._send_dto(command, command=True, key=idempotency_key)[0]

    @override
    def dispatch_with_meta(
        self, command: object, *, idempotency_key: str | None = None
    ) -> tuple[object, bool]:
        result, response = self._send_dto(command, command=True, key=idempotency_key)
        replayed = (response.get_header("idempotency-replayed") or "").strip().lower() == "true"
        return result, replayed

    @override
    def safe_retry_deadline(self) -> datetime:
        if self._receipt_deadline is None:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Server did not report retry retention")
        return self._receipt_deadline

    @override
    def dispatch_before(self, command: object, *, idempotency_key: str, safe_until: datetime) -> object:
        if self._expected_instance_id is None or safe_until.tzinfo is None:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Safe retries require a pinned API and UTC deadline"
            )
        return self._send_dto(command, command=True, key=idempotency_key, safe_until=safe_until)[0]

    @override
    def ask(self, query: object) -> object:
        return self._send_dto(query, command=False)[0]

    @override
    def ask_with_meta(self, query: object) -> tuple[object, QueryMeta]:
        result, response = self._send_dto(query, command=False)
        cursor = response.get_header("planner-events-cursor") or response.get_header("skm-events-cursor")
        if cursor is None:
            return result, QueryMeta(events_cursor=None)
        if not re.fullmatch(r"[0-9]{1,19}", cursor) or int(cursor) > 2**63 - 1:
            raise InternalError(ErrorCode.INTERNAL_ERROR, "Invalid HTTP events cursor")
        return result, QueryMeta(events_cursor=int(cursor))

    @override
    def events(
        self,
        *,
        workspace_id: WorkspaceId,
        after: int,
        types: frozenset[str] | None = None,
        wait_seconds: float = 0.0,
    ) -> Iterator[EventEnvelope]:
        params = [("workspace_id", str(workspace_id)), ("after", str(after)), ("snapshot", "true")]
        params.extend(("types", name) for name in sorted(types or ()))
        headers = self._base_headers(accept="text/event-stream")
        headers["Last-Event-ID"] = str(after)
        response = self._send("GET", "/api/v1/events", headers=headers, params=params, retry=False)
        del wait_seconds
        return iter(_parse_sse_frames(response.body.decode("utf-8", errors="replace"), workspace_id))

    @override
    def project_events(
        self,
        *,
        project_id: ProjectId,
        workspace_id: WorkspaceId,
        after: int,
        types: frozenset[str] | None = None,
        wait_seconds: float = 0.0,
    ) -> Iterator[EventEnvelope]:
        params = [("after", str(after))]
        if wait_seconds <= 0:
            params.append(("snapshot", "true"))
        params.extend(("types", name) for name in sorted(types or ()))
        headers = self._base_headers(accept="text/event-stream")
        headers["Last-Event-ID"] = str(after)
        response = self._send(
            "GET", f"/api/v1/projects/{project_id}/events/stream", headers=headers, params=params, retry=False
        )
        return iter(_parse_sse_frames(response.body.decode("utf-8", errors="replace"), workspace_id))

    @override
    def upload_blob(
        self,
        workspace_id: WorkspaceId,
        stream: Iterable[bytes],
        *,
        size: int,
        expected_digest: str | None = None,
        media_type: str | None = None,
    ) -> StagedBlobRef:
        if type(size) is not int or size < 0:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Upload size must be a nonnegative integer")
        buf = bytearray()
        digest = hashlib.sha256()
        for chunk in stream:
            buf.extend(chunk)
            digest.update(chunk)
            if len(buf) > size:
                raise ValidationFailed(ErrorCode.BLOB_DIGEST_MISMATCH, "Upload exceeds declared size")
        actual = "sha256:" + digest.hexdigest()
        if len(buf) != size or (expected_digest is not None and actual != expected_digest):
            raise ValidationFailed(ErrorCode.BLOB_DIGEST_MISMATCH, "Upload size or digest mismatch")

        headers = self._base_headers(accept="application/json")
        headers.update(
            {
                "Content-Type": _OCTETS,
                "Content-Length": str(size),
                "Planner-Expected-Digest": actual,
                "Idempotency-Key": self.new_idempotency_key(),
            }
        )
        params = [("media_type", media_type)] if media_type is not None else None
        response = self._send(
            "POST",
            f"/api/v1/workspaces/{workspace_id}/blobs",
            headers=headers,
            params=params,
            body=bytes(buf),
            retry=True,
        )
        data = response.json()
        if response.status_code != 201 or not isinstance(data, dict):
            raise InternalError(ErrorCode.INTERNAL_ERROR, "Invalid staged blob response")
        parsed = cast("dict[str, Any]", data)
        return StagedBlobRef(
            staged_blob_id=UUID(str(parsed["staged_blob_id"])),
            workspace_id=WorkspaceId(UUID(str(parsed["workspace_id"]))),
            digest=str(parsed["digest"]),
            size=int(parsed["size"]),
            media_type=str(parsed["media_type"]),
        )

    @override
    def open_file_version_content(self, file_version_id: FileVersionId) -> BinaryIO:
        headers = self._base_headers(accept=_OCTETS)
        response = self._send("GET", f"/api/v1/file-versions/{file_version_id}/content", headers=headers)
        return cast("BinaryIO", io.BytesIO(response.body))


def open_http_client(
    bootstrap: BootstrapConfig,
    environ: Mapping[str, str],
    *,
    as_token: str | None = None,
    credential: SecretValue | None = None,
    on_secret: Callable[[str], None] = lambda _value: None,
    transport: HttpTransport | None = None,
) -> HttpPlannerClient:
    """Open an authenticated ``HttpPlannerClient`` pinned to ``bootstrap.instance_id``."""
    if not bootstrap.api_endpoint:
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "HTTP profile requires an API endpoint")
    if credential is not None:
        token = credential
    elif as_token is not None:
        on_secret(as_token)
        token = SecretValue(SecretRef.parse("secret://env/PLANNER_API_TOKEN"), as_token)
    else:
        token = http_credential(bootstrap, environ, on_secret)

    verify: ssl.SSLContext | bool = (
        ssl.create_default_context(cafile=str(bootstrap.api_ca_bundle)) if bootstrap.api_ca_bundle else True
    )
    redactor = Redactor()
    redactor.register_secret(token.reveal())
    host_id = bootstrap.host_id if isinstance(bootstrap.host_id, UUID) else None
    return HttpPlannerClient(
        bootstrap.api_endpoint,
        token,
        timeout_seconds=bootstrap.api_timeout_seconds,
        verify=verify,
        expected_instance_id=bootstrap.instance_id,
        host_id=host_id,
        transport=transport,
        redactor=redactor,
    )
