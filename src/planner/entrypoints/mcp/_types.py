"""Leaf MCP tool specification types (prevents registry <-> tools import cycles)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.access.public import WhoAmIView

from .session import McpSession

__all__ = ["ToolHandler", "ToolSpec"]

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
