"""Inbox decision and human-question MCP tools."""

from __future__ import annotations

from uuid import UUID

from planner.entrypoints.mcp.registry import ToolSpec
from planner.entrypoints.mcp.session import McpSession
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, Forbidden, NotFound, ValidationFailed
from planner.kernel.ids import RunId, TaskId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution.public import (
    InboxRepository,
    RunRepository,
    RunTaskRepository,
    open_decision_request,
)

__all__ = ["TOOLS"]


def _parse_uuid(raw: object, field: str) -> UUID:
    if not isinstance(raw, str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID string")
    try:
        return UUID(raw)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID") from None


def _resolve_bound_run_id(session: McpSession, arguments: JsonObject) -> RunId:
    raw_run = arguments.get("run_id")
    supplied = RunId(_parse_uuid(raw_run, "run_id")) if raw_run is not None else None
    if session.is_stage_bound and session.run_id is not None:
        if supplied is not None and supplied != session.run_id:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "Stage MCP call cannot reference a different run_id than the active assignment",
                details={"assignment_run_id": str(session.run_id), "supplied_run_id": str(supplied)},
            )
        return session.run_id
    resolved = supplied if supplied is not None else session.run_id
    if resolved is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "run_id is required")
    return resolved


def _resolve_bound_task_id(session: McpSession, arguments: JsonObject) -> TaskId | None:
    raw_task = arguments.get("task_id")
    supplied = TaskId(_parse_uuid(raw_task, "task_id")) if raw_task is not None else None
    if session.task_id is not None:
        if supplied is not None and supplied != session.task_id:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "Stage MCP call cannot target a different task_id than the active assignment",
                details={"assignment_task_id": str(session.task_id), "supplied_task_id": str(supplied)},
            )
        return session.task_id
    return supplied


def _ask_question(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Execution store unavailable in session"
        )
    run_id = _resolve_bound_run_id(session, arguments)
    bound_task_id = _resolve_bound_task_id(session, arguments)
    prompt = arguments.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "prompt must be a non-empty string")
    raw_options = arguments.get("options")
    options: list[str]
    if isinstance(raw_options, list) and all(isinstance(o, str) and o.strip() for o in raw_options):
        options = [str(o).strip() for o in raw_options]
    else:
        options = ["approve", "reject"]
    meta = RequestMeta("mcp-ask-question", Surface.MCP, None, session.app.clock.now())
    with session.app.uow_factory(meta, readonly=False) as uow:
        run = uow.repo(RunRepository).get(run_id)
        if run.project_id != session.project_id:
            raise NotFound(ErrorCode.NOT_FOUND, "Run not found", details={"run_id": str(run_id)})
        task_repo = uow.repo(RunTaskRepository)
        if bound_task_id is not None:
            task = task_repo.get(bound_task_id)
            if task.run_id != run_id:
                raise ValidationFailed(
                    ErrorCode.INVALID_REFERENCE,
                    "task_id does not belong to the specified run",
                    details={"run_id": str(run_id), "task_id": str(bound_task_id)},
                )
            task_id = task.id
        else:
            if session.is_stage_bound:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "task_id is required for stage-bound decision requests without bound task context",
                )
            tasks = list(task_repo.list_for_run(run_id))
            if not tasks:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "task_id is required when run has no tasks")
            if len(tasks) > 1:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "task_id is required when a run has multiple tasks",
                )
            task_id = tasks[0].id
        req = open_decision_request(
            uow,
            run_id=run_id,
            task_id=task_id,
            prompt=prompt.strip(),
            options=options,
            ids=session.app.ids,
            now=session.app.clock.now(),
        )
        uow.commit()
        return {
            "request_id": str(req.id),
            "run_id": str(req.run_id),
            "task_id": str(req.task_id),
            "status": req.status.value,
            "prompt": req.prompt,
            "options": list(req.options),
        }


def _list_decisions(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Execution store unavailable in session"
        )
    run_id = _resolve_bound_run_id(session, arguments)
    meta = RequestMeta("mcp-list-decisions", Surface.MCP, None, session.app.clock.now())
    with session.app.uow_factory(meta, readonly=True) as uow:
        run = uow.repo(RunRepository).get(run_id)
        if run.project_id != session.project_id:
            raise NotFound(ErrorCode.NOT_FOUND, "Run not found", details={"run_id": str(run_id)})
        items = uow.repo(InboxRepository).list_open_for_run(run_id)
        return {
            "run_id": str(run_id),
            "items": [
                {
                    "request_id": str(item.id),
                    "task_id": str(item.task_id),
                    "status": item.status.value,
                    "prompt": item.prompt,
                    "options": list(item.options),
                }
                for item in items
            ],
        }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="planner_ask_question",
        description="Open a decision or clarification request in the run inbox.",
        module="execution",
        permission="step.note",
        input_schema={
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "run_id": {"type": "string", "format": "uuid"},
                "task_id": {"type": "string", "format": "uuid"},
                "prompt": {"type": "string", "minLength": 1},
                "options": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        handler=_ask_question,
    ),
    ToolSpec(
        name="planner_list_decisions",
        description="List open inbox decision requests for a run.",
        module="execution",
        permission="run.read",
        input_schema={
            "type": "object",
            "properties": {"run_id": {"type": "string", "format": "uuid"}},
            "additionalProperties": False,
        },
        handler=_list_decisions,
    ),
)
