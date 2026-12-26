"""Synchronous MCP request dispatch shared by stdio NDJSON and HTTP Stage MCP."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, TextIO
from uuid import UUID

from planner import __version__
from planner.application_bus.client import PlannerClient
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, PlannerError, PreconditionFailed
from planner.kernel.json_types import JsonObject, JsonValue
from planner.platform.logging.logger import get_logger
from planner.platform.logging.redaction import Redactor
from planner.platform.schema.validator import SchemaValidator

from . import protocol, registry
from .registry import ToolSpec
from .session import McpSession
from .truncation import AuthoringReceipts

if TYPE_CHECKING:
    from planner.bootstrap.composition import App

__all__ = ["McpServer", "handle_jsonrpc", "serve", "serve_stage"]

_LOG = get_logger("entrypoints.mcp")
_FETCH = "planner_fetch"
_FETCH_INPUT_SCHEMA: JsonObject = {
    "type": "object",
    "required": ["receipt"],
    "properties": {"receipt": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}


def _tool_result(payload: JsonValue, *, is_error: bool = False) -> JsonObject:
    body = protocol.json_text(payload)
    body.encode("utf-8")
    return {"content": [{"type": "text", "text": body}], "isError": is_error}


def _invalid_params(name: str, issues: list[JsonValue]) -> protocol.RpcError:
    return protocol.RpcError(protocol.INVALID_PARAMS, f"invalid params for {name}", data={"issues": issues})


class McpServer:
    """JSON-RPC 2.0 MCP server bound to an ``McpSession`` and continuation receipt store."""

    def __init__(self, session: McpSession, *, receipts: AuthoringReceipts | None = None) -> None:
        self.session = session
        self.receipts = receipts if receipts is not None else AuthoringReceipts()

    @staticmethod
    def _validate_args(name: str, schema: JsonObject, value: JsonValue) -> JsonObject:
        validator = SchemaValidator(schema, {}, dialect_free_inputs=True)
        issues = validator.issues(value)
        if issues:
            raise _invalid_params(name, [issue.to_json() for issue in issues])
        if not isinstance(value, dict):
            raise _invalid_params(name, [{"pointer": "", "code": "type", "message": "expected object"}])
        return value

    def _fetch(self, arguments: JsonValue) -> JsonValue:
        if not self.session.allows_tool(_FETCH):
            raise Forbidden(ErrorCode.FORBIDDEN, f"Access denied for {_FETCH}")
        args = self._validate_args(_FETCH, _FETCH_INPUT_SCHEMA, arguments)
        token = str(args["receipt"])
        receipt = self.receipts.get(
            token,
            assignment_id=self.session.assignment_id,
            principal_id=self.session.actor.principal_id,
        )
        tool = registry.lookup_tool(registry.all_tools(), receipt.tool)
        if tool is None or not tool.visible_in(self.session):
            raise protocol.RpcError(protocol.METHOD_NOT_FOUND, "unknown tool")
        identity = self.session.refresh()
        if not tool.enabled(self.session):
            raise PreconditionFailed(
                ErrorCode.MODULE_DISABLED,
                f"Module {tool.module} is disabled",
                details={"module": tool.module},
            )
        if not tool.permitted(identity):
            raise Forbidden(ErrorCode.FORBIDDEN, f"Access denied for {tool.name}")
        return self.receipts.fetch_next(receipt, self.session.max_response_tokens)

    def _call(self, params: JsonObject) -> JsonObject:
        name = params.get("name")
        if not isinstance(name, str):
            raise _invalid_params(
                "tools/call", [{"pointer": "/name", "code": "type", "message": "expected a tool name"}]
            )
        try:
            identity = self.session.refresh()
            arguments = params.get("arguments", {})
            if name == _FETCH:
                return _tool_result(self._fetch(arguments))
            tool: ToolSpec | None = registry.lookup_tool(registry.all_tools(), name)
            if tool is None or not tool.visible_in(self.session):
                raise protocol.RpcError(protocol.METHOD_NOT_FOUND, f"unknown tool: {name}")
            permitted = tool.permitted(identity)
            if not tool.enabled(self.session):
                if self.session.is_assignment and not permitted:
                    raise Forbidden(ErrorCode.FORBIDDEN, f"Access denied for {tool.name}")
                raise PreconditionFailed(
                    ErrorCode.MODULE_DISABLED,
                    f"Module {tool.module} is disabled",
                    details={"module": tool.module},
                )
            args = self._validate_args(name, tool.input_schema, arguments)
            if not permitted:
                raise Forbidden(ErrorCode.FORBIDDEN, f"Access denied for {tool.name}")
            payload = tool.handler(self.session, args)
            rendered = self.receipts.render(
                name,
                args,
                payload,
                self.session.max_response_tokens,
                assignment_id=self.session.assignment_id,
                principal_id=self.session.actor.principal_id,
            )
            return _tool_result(rendered)
        except PlannerError as error:
            problem = error.to_problem()
            problem.pop("retryable", None)
            redactor = self.session.app.redactor if self.session.app is not None else Redactor()
            redacted = redactor.document(problem)
            return _tool_result({"error": redacted}, is_error=True)

    def dispatch(self, request: protocol.Request) -> JsonObject:
        method = request.method
        if method not in {"initialize", "ping", "tools/list", "tools/call"}:
            raise protocol.RpcError(protocol.METHOD_NOT_FOUND, f"unknown method: {method}")
        params = request.params
        if not isinstance(params, dict):
            raise _invalid_params(
                method, [{"pointer": "", "code": "type", "message": "expected a params object"}]
            )
        if method == "initialize":
            payload: JsonObject = {
                "protocolVersion": protocol.negotiate_version(params.get("protocolVersion")),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "planner", "version": __version__},
                "instructions": (
                    f"Planner project {self.session.project_id}. Permissions come from the session token."
                ),
            }
        elif method == "tools/list":
            identity = self.session.refresh()
            payload = {"tools": [*registry.published_tools(self.session, identity)]}
        elif method == "tools/call":
            payload = self._call(params)
        else:
            payload = {}
        return protocol.result(request.request_id, payload)


def handle_jsonrpc(server: McpServer, message: JsonValue) -> JsonObject | None:
    """Process one parsed JSON-RPC 2.0 message, returning a response object or ``None`` for notifications."""
    try:
        request = protocol.Request.parse(message)
    except protocol.RpcError as error:
        return error.response(None)
    if request.notification or request.method == "notifications/initialized":
        return None
    try:
        return server.dispatch(request)
    except protocol.RpcError as error:
        return error.response(request.request_id)
    except Exception as error:  # noqa: BLE001 -- isolate unexpected failures from the MCP loop
        _LOG.error("mcp.dispatch_failed", exc=error)
        return protocol.RpcError(protocol.INTERNAL_ERROR, "Internal error").response(request.request_id)


def _serve(server: McpServer, stdin: TextIO, stdout: TextIO, admit: Callable[[], None] = lambda: None) -> int:
    while True:
        try:
            message = protocol.read_message(stdin)
        except EOFError:
            return 0
        except (ValueError, RecursionError):
            _LOG.warning("mcp.invalid_json")
            continue
        admit()
        response = handle_jsonrpc(server, message)
        if response is not None:
            protocol.write_message(stdout, response)


def serve(app: App | None, session: McpSession, stdin: TextIO, stdout: TextIO) -> int:
    """Serve stdio MCP over NDJSON for a bound ``McpSession``."""
    bound = replace(session, app=app) if app is not None and session.app is None else session
    return _serve(McpServer(bound), stdin, stdout)


def serve_stage(
    client: PlannerClient,
    project: UUID,
    tools: frozenset[str],
    admit: Callable[[], None],
    stdin: TextIO,
    stdout: TextIO,
    *,
    app: App | None = None,
) -> int:
    """Serve assignment-scoped stdio Stage MCP with per-request live admission."""
    session = McpSession.open(client, project_id=project, stage_tools=tools, app=app)
    if not session.is_assignment:
        raise Forbidden(ErrorCode.FORBIDDEN, "Stage MCP requires assignment authority")
    return _serve(McpServer(session), stdin, stdout, admit)
