"""Typed ASGI 3.0 primitives with live Starlette/Uvicorn integration when installed.

When ``starlette`` is installed in the runtime environment, ``build_asgi_app`` constructs a real
``starlette.applications.Starlette`` application and ``serve_uvicorn`` runs ``uvicorn.Server``.
When ``starlette`` is absent (such as in the minimal frozen dev lock), the module provides a
standards-compliant ASGI 3.0 fallback with identical request/response/middleware/streaming
semantics so strict type checks and in-process integration tests execute without skipping.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass, field
from functools import partial
from http.cookies import SimpleCookie
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast, override
from urllib.parse import parse_qsl, unquote

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable

__all__ = [
    "ASGIApp",
    "AsgiRoute",
    "Headers",
    "HttpException",
    "JSONResponse",
    "Message",
    "MiddlewareSpec",
    "QueryParams",
    "Receive",
    "Request",
    "Response",
    "Scope",
    "Send",
    "StreamingResponse",
    "build_asgi_app",
    "compile_path",
    "has_starlette",
    "run_in_threadpool",
    "serve_uvicorn",
]

type Scope = dict[str, Any]
type Message = dict[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]
type ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]
type RouteHandler = Callable[[Request], Awaitable[Response]]
type ExceptionHandler = Callable[[Request, Exception], Awaitable[Response]]


def _load_starlette() -> SimpleNamespace | None:
    try:
        return SimpleNamespace(
            applications=import_module("starlette.applications"),
            concurrency=import_module("starlette.concurrency"),
            exceptions=import_module("starlette.exceptions"),
            middleware=import_module("starlette.middleware"),
            requests=import_module("starlette.requests"),
            responses=import_module("starlette.responses"),
            routing=import_module("starlette.routing"),
        )
    except ModuleNotFoundError:
        return None


_STARLETTE: SimpleNamespace | None = _load_starlette()


def has_starlette() -> bool:
    """Return ``True`` when the real ``starlette`` package is available."""
    return _STARLETTE is not None


async def run_in_threadpool[T](func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Execute a synchronous callable off the event loop."""
    if _STARLETTE is not None:
        return cast("T", await _STARLETTE.concurrency.run_in_threadpool(func, *args, **kwargs))
    return await asyncio.to_thread(partial(func, *args, **kwargs))


class HttpException(Exception):
    """Framework-neutral HTTP status error (404/405)."""

    def __init__(
        self,
        status_code: int,
        detail: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = dict(headers or {})


class Headers:
    """Case-insensitive multi-value HTTP header view matching Starlette's ``Headers`` API."""

    def __init__(self, raw: Sequence[tuple[bytes, bytes]] = ()) -> None:
        self._items: list[tuple[str, str]] = [
            (k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in raw
        ]

    def get(self, key: str, default: str | None = None) -> str | None:
        target = key.lower()
        for name, value in self._items:
            if name == target:
                return value
        return default

    def getlist(self, key: str) -> list[str]:
        target = key.lower()
        return [value for name, value in self._items if name == target]

    def __getitem__(self, key: str) -> str:
        found = self.get(key)
        if found is None:
            raise KeyError(key)
        return found

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None

    def items(self) -> list[tuple[str, str]]:
        return list(self._items)


class QueryParams:
    """Multi-value query string view matching Starlette's ``QueryParams`` API."""

    def __init__(self, query_string: bytes | str = b"") -> None:
        raw = query_string.decode("latin-1") if isinstance(query_string, bytes) else query_string
        self._items: list[tuple[str, str]] = list(parse_qsl(raw, keep_blank_values=True))

    def get(self, key: str, default: str | None = None) -> str | None:
        for name, value in self._items:
            if name == key:
                return value
        return default

    def getlist(self, key: str) -> list[str]:
        return [value for name, value in self._items if name == key]

    def multi_items(self) -> list[tuple[str, str]]:
        return list(self._items)

    def items(self) -> list[tuple[str, str]]:
        return list(dict(self._items).items())

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None


class _State:
    def __init__(self, backing: dict[str, Any] | None = None) -> None:
        object.__setattr__(self, "_state", backing if backing is not None else {})

    def __getattr__(self, key: str) -> Any:
        state = cast("dict[str, Any]", object.__getattribute__(self, "_state"))
        if key in state:
            return state[key]
        raise AttributeError(key)

    @override
    def __setattr__(self, key: str, value: Any) -> None:
        state = cast("dict[str, Any]", object.__getattribute__(self, "_state"))
        state[key] = value


class Request:
    """ASGI 3.0 HTTP Request wrapper compatible with Starlette's ``Request`` surface."""

    def __init__(self, scope: Scope, receive: Receive | None = None) -> None:
        self.scope = scope
        self._receive = receive
        self._body: bytes | None = None
        state_dict = scope.setdefault("state", {})
        self.state = _State(state_dict)
        self.headers = Headers(cast("Sequence[tuple[bytes, bytes]]", scope.get("headers", ())))
        self.query_params = QueryParams(cast("bytes | str", scope.get("query_string", b"")))
        self.path_params: dict[str, str] = dict(cast("Mapping[str, str]", scope.get("path_params", {})))
        self._cookies: dict[str, str] | None = None

    @property
    def method(self) -> str:
        return str(self.scope.get("method", "GET")).upper()

    @property
    def app(self) -> Any:
        return self.scope.get("app")

    @property
    def client(self) -> tuple[str, int] | None:
        raw: Any = self.scope.get("client")
        if isinstance(raw, (tuple, list)):
            raw_seq = cast("tuple[Any, ...] | list[Any]", raw)
            if len(raw_seq) == 2:
                return (str(raw_seq[0]), int(raw_seq[1]))
        return None

    @property
    def cookies(self) -> dict[str, str]:
        if self._cookies is None:
            parsed: dict[str, str] = {}
            for header in self.headers.getlist("cookie"):
                for part in header.split(";"):
                    segment = part.strip()
                    if not segment or "=" not in segment:
                        continue
                    jar = SimpleCookie()
                    with suppress(Exception):
                        jar.load(segment)
                    for name, morsel in jar.items():
                        parsed[name] = morsel.value
            self._cookies = parsed
        return self._cookies

    async def body(self) -> bytes:
        if self._body is not None:
            return self._body
        if self._receive is None:
            self._body = b""
            return b""
        chunks: list[bytes] = []
        while True:
            message = await self._receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                if isinstance(chunk, (bytes, bytearray)):
                    chunks.append(bytes(chunk))
                if not message.get("more_body", False):
                    break
            elif message.get("type") == "http.disconnect":
                break
        self._body = b"".join(chunks)
        return self._body


class MutableHeaders(dict[str, str]):
    """Simple case-preserving header dictionary with Starlette-like ``append``/``raw``."""

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        super().__init__()
        self._raw: list[tuple[bytes, bytes]] = []
        if initial:
            for k, v in initial.items():
                self[k] = v

    @override
    def __setitem__(self, key: str, value: str) -> None:
        lower = key.lower()
        self._raw = [(k, v) for k, v in self._raw if k.decode("latin-1").lower() != lower]
        self._raw.append((key.encode("latin-1"), value.encode("latin-1")))
        super().__setitem__(key, value)

    def append(self, key: str, value: str) -> None:
        self._raw.append((key.encode("latin-1"), value.encode("latin-1")))
        super().__setitem__(key, value)

    def update(self, other: Mapping[str, str] | Iterable[tuple[str, str]] = (), **kwargs: str) -> None:  # type: ignore[override]
        if isinstance(other, Mapping):
            for k, v in cast("Mapping[str, str]", other).items():
                self[k] = v
        else:
            for k, v in other:
                self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    @property
    def raw(self) -> list[tuple[bytes, bytes]]:
        return list(self._raw)


class Response:
    """ASGI 3.0 HTTP response."""

    def __init__(
        self,
        content: bytes | str = b"",
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.media_type = media_type
        self.body = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        self.headers = MutableHeaders(headers)
        if media_type is not None and not any(k.lower() == "content-type" for k in self.headers):
            ct = f"{media_type}; charset=utf-8" if media_type.startswith("text/") else media_type
            self.headers["content-type"] = ct
        if status_code not in {204, 304} and not any(k.lower() == "content-length" for k in self.headers):
            self.headers["content-length"] = str(len(self.body))

    def set_cookie(
        self,
        key: str,
        value: str = "",
        *,
        max_age: int | None = None,
        path: str = "/",
        httponly: bool = False,
        secure: bool = False,
        samesite: str = "lax",
    ) -> None:
        parts = [f"{key}={value}", f"Path={path}"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if httponly:
            parts.append("HttpOnly")
        if secure:
            parts.append("Secure")
        if samesite:
            parts.append(f"SameSite={samesite}")
        self.headers.append("set-cookie", "; ".join(parts))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        del receive
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.headers.raw})
        body = b"" if str(scope.get("method", "GET")).upper() == "HEAD" else self.body
        await send({"type": "http.response.body", "body": body, "more_body": False})


class JSONResponse(Response):
    """ASGI 3.0 JSON HTTP response."""

    def __init__(
        self,
        content: Any,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str = "application/json",
    ) -> None:
        encoded = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
            "utf-8"
        )
        super().__init__(encoded, status_code=status_code, headers=headers, media_type=media_type)


class StreamingResponse(Response):
    """ASGI 3.0 streaming response supporting SSE and disconnect listening."""

    def __init__(
        self,
        content: AsyncIterable[str | bytes] | AsyncGenerator[str] | AsyncGenerator[bytes],
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        self.body_iterator = content
        self.status_code = status_code
        self.media_type = media_type
        self.body = b""
        self.headers = MutableHeaders(headers)
        if media_type is not None and not any(k.lower() == "content-type" for k in self.headers):
            ct = f"{media_type}; charset=utf-8" if media_type.startswith("text/") else media_type
            self.headers["content-type"] = ct

    async def stream_response(self, send: Send) -> None:
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.headers.raw})
        async for chunk in self.body_iterator:
            data = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
            await send({"type": "http.response.body", "body": data, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def listen_for_disconnect(self, receive: Receive) -> None:
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                break

    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        del scope
        stream_task = asyncio.create_task(self.stream_response(send))
        disconnect_task = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, pending = await asyncio.wait(
                (stream_task, disconnect_task), return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with suppress(OSError):
                    task.result()
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                await cast("Awaitable[None]", aclose())


_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::([a-zA-Z_]+))?\}")


def compile_path(path: str) -> tuple[re.Pattern[str], str, dict[str, str]]:
    """Compile a Starlette-style path template (``/api/v1/items/{id}`` or ``{rest:path}``)."""
    regex_parts: list[str] = ["^"]
    converters: dict[str, str] = {}
    pos = 0
    for match in _PARAM_RE.finditer(path):
        regex_parts.append(re.escape(path[pos : match.start()]))
        name = match.group(1)
        conv = match.group(2) or "str"
        converters[name] = conv
        pattern = ".+" if conv == "path" else "[^/]+"
        regex_parts.append(f"(?P<{name}>{pattern})")
        pos = match.end()
    regex_parts.append(re.escape(path[pos:]))
    regex_parts.append(r"\Z")
    return re.compile("".join(regex_parts)), path, converters


@dataclass(frozen=True, slots=True)
class AsgiRoute:
    """Declarative ASGI route definition convertible to Starlette ``Route``."""

    path: str
    endpoint: RouteHandler
    methods: tuple[str, ...] = ("GET",)
    name: str | None = None

    def normalized_methods(self) -> frozenset[str]:
        result = {m.upper() for m in self.methods}
        if "GET" in result:
            result.add("HEAD")
        return frozenset(result)


@dataclass(frozen=True, slots=True)
class MiddlewareSpec:
    """Ordered ASGI middleware registration ``cls(app, *args, **kwargs)``."""

    cls: Callable[..., ASGIApp]
    args: tuple[Any, ...] = ()
    kwargs: Mapping[str, Any] = field(default_factory=dict[str, Any])


class PlannerAsgiApp:
    """Native ASGI 3.0 fallback router & lifespan manager matching Starlette's public interface."""

    def __init__(
        self,
        *,
        routes: Sequence[AsgiRoute],
        middleware: Sequence[MiddlewareSpec] = (),
        exception_handlers: Mapping[type[Exception], ExceptionHandler] | None = None,
        lifespan: Callable[[Any], AbstractAsyncContextManager[None]] | None = None,
    ) -> None:
        self.routes = list(routes)
        self._compiled = [
            (route, compile_path(route.path)[0], route.normalized_methods()) for route in routes
        ]
        self._exception_handlers = dict(exception_handlers or {})
        self._lifespan = lifespan
        self.state = _State()
        app: ASGIApp = self._router
        for spec in reversed(middleware):
            app = spec.cls(app, *spec.args, **dict(spec.kwargs))
        self._stack = app

    async def _router(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", "/"))
        method = str(scope.get("method", "GET")).upper()
        allowed: set[str] = set()
        for route, pattern, methods in self._compiled:
            match = pattern.match(path)
            if match is None:
                continue
            if method in methods:
                scope["path_params"] = {k: unquote(v) for k, v in match.groupdict().items()}
                request = Request(scope, receive)
                response = await route.endpoint(request)
                await response(scope, receive, send)
                return
            allowed.update(methods)
        if allowed:
            exc = HttpException(405, "Method Not Allowed", headers={"Allow": ", ".join(sorted(allowed))})
        else:
            exc = HttpException(404, "Not Found")
        handler = self._exception_handlers.get(HttpException)
        if handler is not None:
            response = await handler(Request(scope, receive), exc)
            await response(scope, receive, send)
            return
        await Response(exc.detail, status_code=exc.status_code, headers=exc.headers)(scope, receive, send)

    async def _handle_lifespan(self, receive: Receive, send: Send) -> None:
        cm = self._lifespan(self) if self._lifespan is not None else None
        entered = False
        while True:
            message = await receive()
            kind = message.get("type")
            if kind == "lifespan.startup":
                try:
                    if cm is not None:
                        await cm.__aenter__()
                        entered = True
                except Exception as exc:  # noqa: BLE001 -- ASGI lifespan startup failure protocol
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif kind == "lifespan.shutdown":
                try:
                    if cm is not None and entered:
                        await cm.__aexit__(None, None, None)
                except Exception as exc:  # noqa: BLE001 -- ASGI lifespan shutdown failure protocol
                    await send({"type": "lifespan.shutdown.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope["app"] = self
        if scope.get("type") == "lifespan":
            await self._handle_lifespan(receive, send)
            return
        await self._stack(scope, receive, send)


def _adapt_starlette_endpoint(endpoint: RouteHandler) -> Callable[[Any], Awaitable[Any]]:
    async def _wrapped(starlette_request: Any) -> Any:
        req = Request(starlette_request.scope, starlette_request.receive)
        req.path_params = dict(starlette_request.path_params)
        return await endpoint(req)

    return _wrapped


def _adapt_starlette_exc_handler(handler: ExceptionHandler) -> Callable[[Any, Exception], Awaitable[Any]]:
    async def _wrapped(starlette_request: Any, exc: Exception) -> Any:
        req = Request(starlette_request.scope, starlette_request.receive)
        http_exc = HttpException(
            status_code=getattr(exc, "status_code", 500),
            detail=str(getattr(exc, "detail", exc)),
            headers=getattr(exc, "headers", None),
        )
        return await handler(req, http_exc)

    return _wrapped


def build_asgi_app(
    *,
    routes: Sequence[AsgiRoute],
    middleware: Sequence[MiddlewareSpec] = (),
    http_exception_handler: ExceptionHandler | None = None,
    lifespan: Callable[[Any], AbstractAsyncContextManager[None]] | None = None,
    force_fallback: bool = False,
) -> Any:
    """Build a real ``Starlette`` ASGI application when installed, else ``PlannerAsgiApp``."""
    if _STARLETTE is not None and not force_fallback:
        st_routes = [
            _STARLETTE.routing.Route(
                route.path,
                _adapt_starlette_endpoint(route.endpoint),
                methods=list(route.methods),
                name=route.name,
            )
            for route in routes
        ]
        st_middleware = [
            _STARLETTE.middleware.Middleware(spec.cls, *spec.args, **dict(spec.kwargs)) for spec in middleware
        ]
        exc_handlers: dict[Any, Any] = {}
        if http_exception_handler is not None:
            exc_handlers[_STARLETTE.exceptions.HTTPException] = _adapt_starlette_exc_handler(
                http_exception_handler
            )
        return _STARLETTE.applications.Starlette(
            routes=st_routes,
            middleware=st_middleware,
            exception_handlers=exc_handlers,
            lifespan=lifespan,
        )

    fallback_handlers: dict[type[Exception], ExceptionHandler] = {}
    if http_exception_handler is not None:
        fallback_handlers[HttpException] = http_exception_handler
    return PlannerAsgiApp(
        routes=routes,
        middleware=middleware,
        exception_handlers=fallback_handlers,
        lifespan=lifespan,
    )


def serve_uvicorn(
    asgi_app: Any,
    *,
    host: str,
    port: int,
    proxy_headers: bool = False,
    forwarded_allow_ips: list[str] | None = None,
    timeout_graceful_shutdown: int = 30,
) -> None:
    """Run ``asgi_app`` under Uvicorn."""
    try:
        uvicorn = import_module("uvicorn")
    except ModuleNotFoundError as exc:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "uvicorn is required to serve the HTTP API",
            details={"dependency": "uvicorn"},
        ) from exc
    config = uvicorn.Config(
        asgi_app,
        host=host,
        port=port,
        proxy_headers=proxy_headers,
        forwarded_allow_ips=forwarded_allow_ips,
        timeout_graceful_shutdown=timeout_graceful_shutdown,
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.run()
