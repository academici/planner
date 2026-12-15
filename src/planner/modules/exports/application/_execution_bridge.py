"""Local read-only helpers over ``planner.modules.execution.public`` repositories."""

from __future__ import annotations

from typing import Any

from planner.kernel.ids import PlanId, ProjectId, RevisionId, RunId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.public import (
    AttemptRepository,
    CheckExecutionRepository,
    Run,
    RunRepository,
    RunTaskRepository,
)


def _run_to_summary(run: Run, tasks: tuple[Any, ...]) -> JsonObject:
    task_rows: list[JsonValue] = [
        {
            "task_id": str(task.id),
            "display_key": task.display_key,
            "kind": task.kind.value,
            "status": task.status.value,
            "spec_entity_id": None if task.spec_entity_id is None else str(task.spec_entity_id),
        }
        for task in tasks
    ]
    return {
        "run_id": str(run.id),
        "project_id": str(run.project_id),
        "workspace_id": str(run.workspace_id),
        "kind": run.kind.value,
        "status": run.status.value,
        "plan_id": None if run.plan_id is None else str(run.plan_id),
        "revision_id": None if run.revision_id is None else str(run.revision_id),
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
        "tasks": task_rows,
    }


def get_run_summary(uow: UnitOfWork, run_id: RunId) -> JsonObject:
    run = uow.repo(RunRepository).get(run_id)
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    return _run_to_summary(run, tasks)


def get_run_export_metrics(uow: UnitOfWork, run_id: RunId) -> JsonObject:
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    checks = uow.repo(CheckExecutionRepository).list_for_run(run_id)
    attempts = uow.repo(AttemptRepository)
    stages_count = 0
    for task in tasks:
        stages_count += len(attempts.list_stages_for_task(task.id))
    check_rows: list[JsonValue] = [
        {"check_key": check.check_key, "outcome": check.outcome} for check in checks
    ]
    return {
        "task_count": len(tasks),
        "stage_count": stages_count,
        "checks": check_rows,
        "steps": [],
    }


def latest_run_outcome(
    uow: UnitOfWork,
    project_id: ProjectId,
    plan_id: PlanId | None = None,
    *,
    revision_id: RevisionId | None = None,
) -> JsonObject | None:
    runs = uow.repo(RunRepository).list_active_for_project(project_id)
    filtered = [
        run
        for run in runs
        if (plan_id is None or run.plan_id == plan_id)
        and (revision_id is None or run.revision_id == revision_id)
    ]
    if not filtered:
        return None
    latest = max(filtered, key=lambda r: (r.updated_at, str(r.id)))
    tasks = uow.repo(RunTaskRepository).list_for_run(latest.id)
    item_statuses: dict[str, JsonValue] = {
        str(task.spec_entity_id): task.status.value
        for task in tasks
        if task.spec_entity_id is not None
    }
    return {
        "run_id": str(latest.id),
        "status": latest.status.value,
        "item_statuses": item_statuses,
    }
