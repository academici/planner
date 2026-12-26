"""Security regression tests for the HTTP boundary, health probes, and HTTP client."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

import pytest

from planner.bootstrap.composition import build_memory_app
from planner.entrypoints.api._asgi import Request, compile_path
from planner.entrypoints.api.app import create_app
from planner.entrypoints.api.health import Health
from planner.entrypoints.cli._http_client import HttpPlannerClient, RawHttpResponse
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.platform.config.secrets import SecretRef, SecretValue


def _asgi_call(
    asgi: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    query_string: str = "",
) -> tuple[int, dict[str, str], bytes]:
    hdrs: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8765")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": query_string.encode("latin-1"),
        "headers": hdrs,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
    }
    sent_body = False
    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for k, v in message.get("headers", ()):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(bytes(message.get("body", b"")))

    asyncio.run(asgi(scope, receive, send))
    return status, resp_headers, b"".join(chunks)


def test_control_characters_in_path_rejected_with_422() -> None:
    app = build_memory_app()
    asgi = create_app(app)
    status, _hdrs, raw = _asgi_call(asgi, "GET", "/health/live\n/bypass")
    assert status == 422
    payload = json.loads(raw.decode("utf-8"))
    assert payload["code"] == ErrorCode.SCHEMA_INVALID.value


def test_compile_path_anchors_with_end_of_string() -> None:
    pattern, _, _ = compile_path("/api/v1/runs/{run_id}/pause")
    assert pattern.match("/api/v1/runs/123/pause\n") is None
    assert pattern.match("/api/v1/runs/123/pause") is not None


def test_request_cookies_survive_malformed_sibling_cookie() -> None:
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"cookie", b"broken\x00cookie=1; planner_session=good_value_123")],
        }
    )
    assert req.cookies.get("planner_session") == "good_value_123"


def test_health_reports_background_disabled_and_caches_refreshes() -> None:
    calls = 0

    def _probe() -> ErrorCode | None:
        nonlocal calls
        calls += 1
        return None

    health = Health(_probe, background_enabled=False)
    assert calls == 1
    health._refresh_sync()
    assert calls == 1  # cached within 30s interval

    app = build_memory_app()
    asgi = create_app(app, background_enabled=False)
    status, _hdrs, raw = _asgi_call(asgi, "GET", "/health/ready")
    assert status == 200
    assert json.loads(raw.decode("utf-8"))["checks"]["background"] == "disabled"


def test_http_client_rejects_non_loopback_plaintext_http() -> None:
    token = SecretValue(SecretRef.parse("secret://env/PLANNER_API_TOKEN"), "planner_live_aaaaaaaa_token")
    with pytest.raises(ValidationFailed) as exc_info:
        HttpPlannerClient("http://api.example.com:8765", token)
    assert exc_info.value.code is ErrorCode.CONFIG_INVALID

    # Loopback plaintext http is permitted by default.
    client = HttpPlannerClient("http://127.0.0.1:8765", token)
    client.close()


def test_http_client_fails_closed_when_expected_instance_id_header_omitted() -> None:
    class _StubTransport:
        def send(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            return RawHttpResponse(status_code=200, headers={}, header_list=(), body=b"{}")

        def close(self) -> None:
            return None

    token = SecretValue(SecretRef.parse("secret://env/PLANNER_API_TOKEN"), "planner_live_aaaaaaaa_token")
    client = HttpPlannerClient(
        "https://api.example.com",
        token,
        expected_instance_id=uuid4(),
        transport=_StubTransport(),
    )
    with pytest.raises(ValidationFailed) as exc_info:
        client.health_ready()
    assert exc_info.value.code is ErrorCode.CONFIG_INVALID
