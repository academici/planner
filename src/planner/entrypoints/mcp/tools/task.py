"""Run and task inspection MCP tools."""

from __future__ import annotations

from uuid import UUID

from planner.entrypoints.mcp.registry import ToolSpec
from planner.entrypoints.mcp.session import McpSession
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, Forbidden, NotFound, ValidationFailed
from planner.kernel.ids import RunId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution.public import RunRepository, RunTaskRepository

__all__ = ["TOOLS"]


def _resolve_run_id(session: McpSession, arguments: JsonObject) -> RunId:
    raw = arguments.get("run_id")
    supplied: RunId | None = None
    if isinstance(raw, str):
        try:
            supplied = RunId(UUID(raw))
        except ValueError:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid run_id") from None
    if session.is_stage_bound and session.run_id is not None:
        if supplied is not None and supplied != session.run_id:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "Stage MCP call cannot reference a different run_id than the active assignment",
                details={"assignment_run_id": str(session.run_id), "supplied_run_id": str(supplied)},
            )
        return session.run_id
    if supplied is not None:
        return supplied
    if session.run_id is not None:
        return session.run_id
    raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "run_id is required")


def _run_status(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Execution store unavailable in session"
        )
    run_id = _resolve_run_id(session, arguments)
    meta = RequestMeta("mcp-run-status", Surface.MCP, None, session.app.clock.now())
    with session.app.uow_factory(meta, readonly=True) as uow:
        run = uow.repo(RunRepository).get(run_id)
        if run.project_id != session.project_id:
            raise NotFound(ErrorCode.NOT_FOUND, "Run not found", details={"run_id": str(run_id)})
        tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
        return {
            "run_id": str(run.id),
            "project_id": str(run.project_id),
            "kind": run.kind.value,
            "status": run.status.value,
            "row_version": run.row_version,
            "task_count": len(tasks),
            "tasks": [
                {
                    "task_id": str(t.id),
                    "display_key": t.display_key,
                    "status": t.status.value,
                    "attempt_count": t.attempt_count,
                }
                for t in tasks
            ],
        }


def _task_list(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Execution store unavailable in session"
        )
    run_id = _resolve_run_id(session, arguments)
    meta = RequestMeta("mcp-task-list", Surface.MCP, None, session.app.clock.now())
    with session.app.uow_factory(meta, readonly=True) as uow:
        run = uow.repo(RunRepository).get(run_id)
        if run.project_id != session.project_id:
            raise NotFound(ErrorCode.NOT_FOUND, "Run not found", details={"run_id": str(run_id)})
        tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
        return {
            "run_id": str(run.id),
            "items": [
                {
                    "task_id": str(t.id),
                    "display_key": t.display_key,
                    "kind": t.kind.value,
                    "status": t.status.value,
                    "fencing_epoch": t.fencing_epoch,
                }
                for t in tasks
            ],
        }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="planner_run_status",
        description="Get status and tasks for an execution run.",
        module="execution",
        permission="run.read",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string", "format": "uuid"}},
            "additionalProperties": False,
        },
        handler=_run_status,
    ),
    ToolSpec(
        name="planner_task_list",
        description="List tasks in a run.",
        module="execution",
        permission="run.read",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string", "format": "uuid"}},
            "additionalProperties": False,
        },
        handler=_task_list,
    ),
)
