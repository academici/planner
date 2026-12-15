"""Local read-only helpers over ``planner.modules.execution.public`` repositories."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from planner.kernel.ids import PlanId, ProjectId, RevisionId, RunId, TaskId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.public import (
    TERMINAL_RUN_STATUSES,
    AttemptRepository,
    CheckExecution,
    CheckExecutionRepository,
    DecisionRecordRepository,
    PlanAcceptanceRepository,
    Run,
    RunRepository,
    RunTaskRepository,
    TaskStatus,
)
from planner.modules.planning import public as planning


def _run_to_summary(
    run: Run,
    tasks: tuple[Any, ...],
    *,
    plan_alias: str,
    revision_no: int,
    title: str,
) -> JsonObject:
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
        "plan_alias": plan_alias,
        "revision_id": None if run.revision_id is None else str(run.revision_id),
        "revision_no": revision_no,
        "title": title,
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
        "started_at": run.created_at.isoformat(),
        "finished_at": run.updated_at.isoformat() if run.status in TERMINAL_RUN_STATUSES else None,
        "tasks": task_rows,
    }


def get_run_summary(uow: UnitOfWork, run_id: RunId) -> JsonObject:
    run = uow.repo(RunRepository).get(run_id)
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    if run.plan_id is not None:
        plan = planning.get_plan_summary(uow, run.plan_id)
        plan_alias = plan.alias
        title = plan.title
    else:
        plan_alias = run.kind.value
        title = f"{run.kind.value} run"
    if run.revision_id is not None:
        revision_no = planning.get_revision_meta(uow, run.revision_id).revision_no
    else:
        revision_no = 0
    return _run_to_summary(run, tasks, plan_alias=plan_alias, revision_no=revision_no, title=title)


def get_run_export_metrics(uow: UnitOfWork, run_id: RunId) -> JsonObject:
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    checks = uow.repo(CheckExecutionRepository).list_for_run(run_id)
    attempts = uow.repo(AttemptRepository)
    decisions = uow.repo(DecisionRecordRepository)

    checks_by_task: dict[TaskId, list[CheckExecution]] = defaultdict(list)
    for check in checks:
        checks_by_task[check.task_id].append(check)

    stages_count = 0
    task_rows: list[JsonValue] = []
    all_steps: list[JsonValue] = []
    for task in tasks:
        stages = attempts.list_stages_for_task(task.id)
        stages_count += len(stages)
        task_decisions = decisions.list_for_task(task.id)
        rework_rounds = sum(1 for d in task_decisions if d.action == "rework")
        accepted_attempt_no: int | None = None
        if task.status is TaskStatus.ACCEPTED and task.current_attempt_id is not None:
            accepted_attempt_no = attempts.get(task.current_attempt_id).attempt_no
        attempts_count = max(
            task.attempt_count,
            len({s.attempt_id for s in stages}),
            1 if task.current_attempt_id is not None else 0,
        )
        task_checks: list[JsonValue] = [
            {
                "check_key": c.check_key,
                "failed": c.outcome != "passed",
                "reused": False,
                "seconds": 0.0,
            }
            for c in checks_by_task.get(task.id, [])
        ]
        task_steps: list[JsonValue] = [
            {
                "group": "reviewer" if "review" in s.stage_type else "executor",
                "seconds": (s.finished_at - s.started_at).total_seconds()
                if s.finished_at is not None
                else None,
                "input_tokens": None,
                "cached_tokens": None,
                "output_tokens": None,
                "cost_usd_micros": None,
            }
            for s in stages
        ]
        all_steps.extend(task_steps)
        task_rows.append(
            {
                "task_id": str(task.id),
                "display_key": task.display_key,
                "status": task.status.value,
                "attempts_count": attempts_count,
                "accepted_attempt_no": accepted_attempt_no,
                "check_fix_rounds": task.check_fix_rounds,
                "review_rounds": task.review_rounds,
                "rework_rounds": rework_rounds,
                "checks": task_checks,
                "steps": task_steps,
            }
        )

    check_rows: list[JsonValue] = [
        {"check_key": check.check_key, "outcome": check.outcome} for check in checks
    ]
    return {
        "task_count": len(tasks),
        "stage_count": stages_count,
        "tasks": task_rows,
        "checks": check_rows,
        "steps": all_steps,
        "findings": [],
        "deviations_accepted": 0,
        "decisions_asked": 0,
        "decisions_answered": 0,
    }


def latest_run_outcome(
    uow: UnitOfWork,
    project_id: ProjectId,
    plan_id: PlanId | None = None,
    *,
    revision_id: RevisionId | None = None,
) -> JsonObject | None:
    runs_by_id: dict[RunId, Run] = {
        run.id: run for run in uow.repo(RunRepository).list_active_for_project(project_id)
    }
    if plan_id is not None:
        acceptance = uow.repo(PlanAcceptanceRepository).latest_for_plan(plan_id)
        if acceptance is not None and acceptance.run_id not in runs_by_id:
            accepted_run = uow.repo(RunRepository).get(acceptance.run_id)
            if accepted_run.project_id == project_id:
                runs_by_id[accepted_run.id] = accepted_run
    filtered = [
        run
        for run in runs_by_id.values()
        if (plan_id is None or run.plan_id == plan_id)
        and (revision_id is None or run.revision_id == revision_id)
    ]
    if not filtered:
        return None
    latest = max(filtered, key=lambda r: (r.updated_at, str(r.id)))
    tasks = uow.repo(RunTaskRepository).list_for_run(latest.id)
    items: dict[str, JsonValue] = {task.display_key: task.status.value for task in tasks}
    item_statuses: dict[str, JsonValue] = {
        str(task.spec_entity_id): task.status.value
        for task in tasks
        if task.spec_entity_id is not None
    }
    return {
        "run_id": str(latest.id),
        "status": latest.status.value,
        "items": items,
        "item_statuses": item_statuses,
    }
