"""Local read-only helpers over ``planner.modules.execution.public`` repositories."""

from __future__ import annotations

from planner.kernel.ids import AttemptId, TaskId
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.public import (
    AttemptRepository,
    CheckExecutionRepository,
    RunRepository,
    RunTaskRepository,
)


def get_attempt_summary(uow: UnitOfWork, attempt_id: AttemptId) -> JsonObject:
    attempt = uow.repo(AttemptRepository).get(attempt_id)
    task = uow.repo(RunTaskRepository).get(attempt.task_id)
    run = uow.repo(RunRepository).get(attempt.run_id)
    return {
        "attempt_id": str(attempt.id),
        "run_id": str(attempt.run_id),
        "task_id": str(attempt.task_id),
        "project_id": str(run.project_id),
        "workspace_id": str(run.workspace_id),
        "attempt_no": attempt.attempt_no,
        "state": attempt.state.value,
        "task_kind": task.kind.value,
        "task_status": task.status.value,
        "work_kind": task.work_kind,
        "profile": task.profile,
        "started_at": attempt.started_at.isoformat(),
        "finished_at": None if attempt.finished_at is None else attempt.finished_at.isoformat(),
    }


def get_attempt_activity(uow: UnitOfWork, attempt_id: AttemptId) -> JsonObject:
    attempt = uow.repo(AttemptRepository).get(attempt_id)
    stages = uow.repo(AttemptRepository).list_stages(attempt_id)
    return {
        "attempt_id": str(attempt.id),
        "state": attempt.state.value,
        "stage_count": len(stages),
        "stages": [
            {
                "stage_id": s.stage_id,
                "stage_type": s.stage_type,
                "round_no": s.round_no,
                "state": s.state.value,
                "outcome_kind": s.outcome_kind,
                "error_code": s.error_code,
            }
            for s in stages
        ],
    }


def list_check_executions(uow: UnitOfWork, attempt_id: AttemptId) -> tuple[JsonObject, ...]:
    attempt = uow.repo(AttemptRepository).get(attempt_id)
    checks = uow.repo(CheckExecutionRepository).list_for_task(attempt.task_id)
    return tuple(
        {
            "check_key": c.check_key,
            "outcome": c.outcome,
            "recorded_at": c.recorded_at.isoformat(),
        }
        for c in checks
    )


def list_task_attempts_for_learning(uow: UnitOfWork, task_id: TaskId) -> tuple[JsonObject, ...]:
    stages = uow.repo(AttemptRepository).list_stages_for_task(task_id)
    seen: dict[str, JsonObject] = {}
    for s in stages:
        key = str(s.attempt_id)
        if key not in seen:
            seen[key] = get_attempt_summary(uow, s.attempt_id)
    return tuple(seen.values())
