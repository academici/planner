"""Plan and draft MCP tools."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from planner.entrypoints.mcp.registry import ToolSpec
from planner.entrypoints.mcp.session import McpSession
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, ValidationFailed
from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.planning import public as planning

__all__ = ["TOOLS"]


def _uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID string")
    try:
        return UUID(value)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID") from None


def _plan_list(session: McpSession, arguments: JsonObject) -> JsonValue:
    state = arguments.get("state", "active")
    limit = arguments.get("limit", 50)
    query = planning.ListPlans.from_json(
        {"project_id": str(session.project_id), "state": state, "limit": limit}
    )
    view = cast("Any", session.client.ask(query))
    return cast("JsonValue", view.to_json())


def _plan_get(session: McpSession, arguments: JsonObject) -> JsonValue:
    plan_id = _uuid(arguments.get("plan_id"), "plan_id")
    view = cast("Any", session.client.ask(planning.GetPlan(plan_id=plan_id)))
    if view.project_id != session.project_id:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "Plan does not belong to the active MCP project",
            details={"plan_id": str(plan_id)},
        )
    return cast("JsonValue", view.to_json())


def _draft_save(session: McpSession, arguments: JsonObject) -> JsonValue:
    plan_id = _uuid(arguments.get("plan_id"), "plan_id")
    view = cast("Any", session.client.ask(planning.GetPlan(plan_id=plan_id)))
    if view.project_id != session.project_id:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "Plan does not belong to the active MCP project",
            details={"plan_id": str(plan_id)},
        )
    cmd = planning.SaveDraft.from_json(arguments)
    res = cast("Any", session.client.dispatch(cmd))
    return cast("JsonValue", res.to_json())


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="planner_plan_list",
        description="List plans in the current project.",
        module="planning",
        permission="plan.read",
        input_schema={
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["active", "archived", "all"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
        handler=_plan_list,
    ),
    ToolSpec(
        name="planner_plan_get",
        description="Get metadata and summary for a plan by ID.",
        module="planning",
        permission="plan.read",
        input_schema={
            "type": "object",
            "required": ["plan_id"],
            "properties": {"plan_id": {"type": "string", "format": "uuid"}},
            "additionalProperties": False,
        },
        handler=_plan_get,
    ),
    ToolSpec(
        name="planner_draft_save",
        description="Save edits to an open plan draft with expected_edit_version concurrency check.",
        module="planning",
        permission="plan.write",
        input_schema={
            "type": "object",
            "required": ["plan_id", "draft_id", "expected_edit_version"],
            "properties": {
                "plan_id": {"type": "string", "format": "uuid"},
                "draft_id": {"type": "string", "format": "uuid"},
                "expected_edit_version": {"type": "integer", "minimum": 1},
            },
            "additionalProperties": True,
        },
        handler=_draft_save,
        assignment_allowed=False,
    ),
)
