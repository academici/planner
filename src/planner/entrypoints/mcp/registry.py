"""MCP tool registry, JSON Schema descriptors, and permission filtering."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.access.public import WhoAmIView

from .session import McpSession

__all__ = [
    "ToolHandler",
    "ToolSpec",
    "all_tools",
    "lookup_tool",
    "published_tools",
]

type ToolHandler = Callable[[McpSession, JsonObject], JsonValue]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Declarative planner MCP tool contract."""

    name: str
    description: str
    module: str
    permission: str
    input_schema: JsonObject
    handler: ToolHandler
    assignment_allowed: bool = True

    def visible_in(self, session: McpSession) -> bool:
        if session.is_assignment and not self.assignment_allowed:
            return False
        return session.allows_tool(self.name)

    def permitted(self, identity: WhoAmIView) -> bool:
        return self.permission in identity.effective_permissions

    def enabled(self, session: McpSession) -> bool:
        if session.app is None:
            return True
        return self.module not in session.app.disabled_modules

    def descriptor(self) -> JsonObject:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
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
    return tuple(
        tool.descriptor()
        for tool in all_tools()
        if tool.visible_in(session) and tool.enabled(session) and tool.permitted(identity)
    )
