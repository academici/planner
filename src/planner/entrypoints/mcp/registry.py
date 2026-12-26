"""MCP tool registry, JSON Schema descriptors, and permission filtering."""

from __future__ import annotations

from collections.abc import Sequence

from planner.kernel.json_types import JsonObject
from planner.modules.access.public import WhoAmIView

from ._types import ToolHandler, ToolSpec
from .session import McpSession

__all__ = [
    "FETCH_TOOL_DESCRIPTOR",
    "ToolHandler",
    "ToolSpec",
    "all_tools",
    "lookup_tool",
    "published_tools",
]

FETCH_TOOL_DESCRIPTOR: JsonObject = {
    "name": "planner_fetch",
    "description": "Fetch the next chunk of a truncated planner MCP response using its continuation receipt.",
    "inputSchema": {
        "type": "object",
        "required": ["receipt"],
        "properties": {"receipt": {"type": "string", "minLength": 1}},
        "additionalProperties": False,
    },
}


def all_tools() -> tuple[ToolSpec, ...]:
    from .tools import TOOLS

    return TOOLS


def lookup_tool(tools: Sequence[ToolSpec], name: str) -> ToolSpec | None:
    for tool in tools:
        if tool.name == name:
            return tool
    return None


def published_tools(session: McpSession, identity: WhoAmIView) -> tuple[JsonObject, ...]:
    tools = [
        tool.descriptor()
        for tool in all_tools()
        if tool.visible_in(session) and tool.enabled(session) and tool.permitted(identity)
    ]
    if session.allows_tool("planner_fetch"):
        tools.append(FETCH_TOOL_DESCRIPTOR)
    return tuple(tools)
