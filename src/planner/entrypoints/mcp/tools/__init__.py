"""Aggregated planner MCP tool registry."""

from __future__ import annotations

from planner.entrypoints.mcp.registry import ToolSpec

from . import memory, notes, plan, questions, task

__all__ = ["TOOLS"]

TOOLS: tuple[ToolSpec, ...] = (
    *plan.TOOLS,
    *task.TOOLS,
    *questions.TOOLS,
    *notes.TOOLS,
    *memory.TOOLS,
)
