"""Collect attempt-local signals after terminal task events."""

from datetime import datetime
from typing import Any, cast
from uuid import UUID

from planner.application_bus.context import SubscriberContext
from planner.application_bus.registry import SubscriberSpec
from planner.kernel.events import EventEnvelope
from planner.kernel.ids import AttemptId, ProjectId, RunId, TaskId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.public import TERMINAL_TASK_STATUSES, TaskStatus
from planner.modules.learning.domain.activity import ACTIVITY_SCHEMA, MAX_EXPOSURE_REFS, Outcome
from planner.modules.learning.generated.commands import extract_candidates_from_json
from planner.modules.learning.ports import ActivityRecordRepository
from planner.modules.workspace import public as workspace

from ._execution_bridge import (
    get_attempt_activity,
    get_attempt_summary,
    get_task_run_context,
    list_check_executions,
    list_task_attempts_for_learning,
)
from .commands.extract_candidates import extract, project_ref

_ACCEPTED = "urn:planner:execution:event:task-advanced:v1"
_FAILED = "urn:planner:execution:event:task-stalled:v1"
_TERMINAL_ADVANCE_ACTIONS = frozenset({"accept", "done", "fail"})
_TERMINAL_TASK_STATUS_VALUES = frozenset(status.value for status in TERMINAL_TASK_STATUSES)
_SUMS = (
    "tools_total",
    "reads_total",
    "retrieval_calls",
    "retrieval_result_chars",
    "retrieval_repeated_queries",
    "usage_input",
    "usage_cache_read",
    "usage_cache_write",
)
_ARRAYS = ("error_loops", "checks", "protected_writes", "workarounds")


def _summed_metrics(activity: JsonObject) -> JsonObject:
    steps = activity.get("activities")
    if activity.get("activity_complete") is not True or not isinstance(steps, list) or not steps:
        return {}
    valid = [step for step in steps if isinstance(step, dict)]
    if len(valid) != len(steps):
        return {}
    metrics: JsonObject = {}
    for name in _SUMS:
        numbers = [step.get(name) for step in valid]
        if all(type(value) is int and value >= 0 for value in numbers):
            metrics[name] = sum(cast("list[int]", numbers))
    for name in _ARRAYS:
        arrays = [step.get(name) for step in valid]
        if all(isinstance(value, list) for value in arrays):
            metrics[name] = [item for array in cast("list[list[JsonValue]]", arrays) for item in array]
    if len(valid) == 1:
        for name in ("reads_unique", "top_rereads", "cache_hit", "agents", "context_window_tokens"):
            if (value := valid[0].get(name)) is not None:
                metrics[name] = value
    return metrics


def _attempt_outcome(event: EventEnvelope, attempt: JsonObject, summary: JsonObject) -> Outcome:
    attempt_id = attempt["attempt_id"]
    state = attempt.get("state")
    is_current = summary.get("current_attempt_id") == attempt_id
    if state == "succeeded" and (
        summary.get("accepted") is True
        or (event.type == _ACCEPTED and event.payload.get("action") in ("accept", "done") and is_current)
    ):
        return Outcome.SUCCESS
    if (
        state in ("failed", "cancelled", "timed_out", "ownership_lost")
        or str(summary.get("end_reason")).casefold() in ("failed", "ownership_lost")
        or (event.type == _FAILED and is_current)
        or (event.type == _ACCEPTED and event.payload.get("action") == "fail" and is_current)
    ):
        return Outcome.FAILURE
    return Outcome.UNKNOWN


def _exposure(activity: JsonObject) -> tuple[str, list[JsonValue]]:
    coverage = activity.get("exposure_coverage")
    raw = activity.get("exposed_lesson_refs")
    if not isinstance(raw, list) or len(raw) > MAX_EXPOSURE_REFS:
        return "unknown", []
    refs: list[JsonValue] = []
    for value in raw:
        if not isinstance(value, dict):
            coverage = "unknown"
            continue
        try:
            lesson_id = str(UUID(str(value["id"]).rsplit(":", 1)[-1]))
            if not isinstance(value["version"], str) or not isinstance(value["content_digest"], str):
                raise ValueError("Invalid lesson provenance")
        except (KeyError, ValueError):
            coverage = "unknown"
            continue
        refs.append({**value, "id": lesson_id})
    return ("complete" if coverage == "complete" else "unknown"), refs


def _summary(
    event: EventEnvelope,
    attempt: JsonObject,
    facts: JsonObject,
    activity: JsonObject,
    observed: datetime,
    check_executions: tuple[JsonObject, ...],
) -> JsonObject:
    outcomes = _attempt_outcome(event, attempt, facts)
    exposure, exposed = _exposure(activity)
    summary = _summed_metrics(activity)
    executed: list[JsonValue] = [
        {
            "command": None,
            "ok": row["outcome"] == "passed",
            "origin": "check_execution",
            "check_key": row["check_key"],
        }
        for row in check_executions
        if row["outcome"] in ("failed", "passed", "error")
    ]
    if executed:
        summary["checks"] = executed + cast("list[JsonValue]", summary.get("checks", []))
    if facts.get("latest_tree_digest") is not None:
        summary["files_changed"] = activity["changed_paths"]
    usage = activity.get("usage")
    if isinstance(usage, dict) and type(usage.get("input_tokens")) is int:
        summary.setdefault("usage_input", usage["input_tokens"])
    task_succeeded = event.type == _ACCEPTED and (
        event.payload.get("action") in ("accept", "done")
        or facts.get("task_status") == TaskStatus.ACCEPTED.value
    )
    return {
        **summary,
        "schema": ACTIVITY_SCHEMA,
        "source_kind": "attempt",
        "source_key": attempt["attempt_id"],
        "outcome": outcomes.value,
        "task_outcome": "success" if task_succeeded else "failure",
        "exposure_coverage": exposure,
        "exposed_lesson_refs": exposed,
        "observed_at": observed.isoformat(),
    }


def task_outcome_signals(event: EventEnvelope, ctx: SubscriberContext, uow: UnitOfWork) -> None:
    run_id = RunId(UUID(str(event.payload["run_id"])))
    task_id = TaskId(UUID(str(event.payload["task_id"])))
    run_ctx = get_task_run_context(uow, run_id, task_id)
    if event.type == _ACCEPTED:
        action = str(event.payload.get("action", ""))
        task_status = str(run_ctx.get("task_status", ""))
        if action not in _TERMINAL_ADVANCE_ACTIONS and task_status not in _TERMINAL_TASK_STATUS_VALUES:
            return
    project_id = str(run_ctx["project_id"])
    workspace_id = workspace.workspace_of_project(uow, ProjectId(UUID(project_id)))
    if workspace_id != event.workspace_id:
        return
    config = ctx.config_for(project_ref(project_id))
    if config.get("learning.signals.enabled") is False:
        return
    records = uow.repo(ActivityRecordRepository)
    attempts = list_task_attempts_for_learning(uow, task_id)
    for attempt in attempts:
        key = str(attempt["attempt_id"])
        if records.exists(workspace_id, key):
            continue
        attempt_id = AttemptId(UUID(key))
        facts = get_attempt_summary(uow, attempt_id)
        activity = get_attempt_activity(uow, attempt_id)
        finished = facts.get("finished_at")
        observed = datetime.fromisoformat(finished) if isinstance(finished, str) else event.occurred_at
        if event.type == _ACCEPTED and facts.get("current_attempt_id") == key and finished is None:
            observed = event.occurred_at
        steps = cast("list[str]", activity.get("source_step_ids", []))
        extract(
            cast(
                "dict[str, Any]",
                extract_candidates_from_json(
                    {
                        "summary": _summary(
                            event, attempt, facts, activity, observed, list_check_executions(uow, attempt_id)
                        ),
                        "project_id": project_id,
                        "attempt_id": key,
                        "task_id": str(task_id),
                        "run_id": str(attempt["run_id"]),
                    }
                ),
            ),
            ctx,
            uow,
            config=config,
            source_refs=tuple({"kind": "step", "id": step} for step in steps),
        )


SUBSCRIBERS = (
    SubscriberSpec("learning.task_outcome_signals", frozenset({_ACCEPTED, _FAILED}), task_outcome_signals),
)
