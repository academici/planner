"""Control-plane maintenance commands invoked by background services (zero CLI/Tokio inside DB tx)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from planner.kernel.ids import ProjectId, RunId, TaskId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.application.dispatch import schedule_ready_tasks
from planner.modules.execution.domain.events import LeaseExpired, RunTimedOut, TaskStalled
from planner.modules.execution.domain.models import (
    AssignmentState,
    AttemptState,
    RunStatus,
    TaskStatus,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    RunRepository,
    RunTaskRepository,
)

__all__ = [
    "autopilot_tick",
    "detect_stalls",
    "enforce_timeouts",
    "expire_leases",
]


def expire_leases(uow: UnitOfWork, *, now: datetime, limit: int = 100) -> int:
    """Expire overdue assignment leases and advance task ``fencing_epoch`` so late workers are fenced."""
    assign_repo = uow.repo(AssignmentRepository)
    task_repo = uow.repo(RunTaskRepository)
    attempt_repo = uow.repo(AttemptRepository)
    overdue = assign_repo.expired_leases(now, limit=limit)
    count = 0
    for assignment, _lease in overdue:
        assign_repo.save(
            replace(
                assignment,
                state=AssignmentState.EXPIRED,
                finished_at=now,
                row_version=assignment.row_version + 1,
            ),
            expected_version=assignment.row_version,
        )
        attempt = attempt_repo.get(assignment.attempt_id)
        if attempt.state is AttemptState.RUNNING:
            attempt_repo.save(replace(attempt, state=AttemptState.TIMED_OUT, finished_at=now))
        task = task_repo.get(assignment.task_id)
        next_epoch = task.fencing_epoch + 1
        task_repo.save(
            replace(
                task,
                status=TaskStatus.READY,
                current_attempt_id=None,
                output_digest=task.output_digest if task.carried_forward_from_task_id is not None else None,
                fencing_epoch=next_epoch,
                last_activity_at=now,
                row_version=task.row_version + 1,
            ),
            expected_version=task.row_version,
        )
        uow.record(
            LeaseExpired(
                run_id=assignment.run_id,
                workspace_id=assignment.workspace_id,
                task_id=assignment.task_id,
                assignment_id=assignment.id,
                fencing_token=assignment.fencing_token,
            )
        )
        count += 1
    return count


def detect_stalls(
    uow: UnitOfWork,
    *,
    now: datetime,
    stall_after_seconds: int = 600,
    limit: int = 100,
) -> tuple[TaskId, ...]:
    """Detect in-flight tasks with no progress/heartbeat past ``stall_after_seconds``."""
    cutoff = now - timedelta(seconds=max(1, stall_after_seconds))
    stalled = uow.repo(RunTaskRepository).list_stalled(cutoff=cutoff, limit=limit)
    detected: list[TaskId] = []
    for task in stalled:
        idle = (
            int((now - task.last_activity_at).total_seconds())
            if task.last_activity_at
            else stall_after_seconds
        )
        uow.record(
            TaskStalled(
                run_id=task.run_id,
                workspace_id=task.workspace_id,
                task_id=task.id,
                idle_seconds=max(0, idle),
            )
        )
        detected.append(task.id)
    return tuple(detected)


def enforce_timeouts(uow: UnitOfWork, *, now: datetime, limit: int = 100) -> int:
    """Fail active runs whose authoritative ``deadline_at`` has elapsed (filtered before LIMIT)."""
    run_repo = uow.repo(RunRepository)
    overdue_runs = run_repo.list_overdue(now=now, limit=limit)
    failed = 0
    for run in overdue_runs:
        run_repo.save(
            replace(run, status=RunStatus.FAILED, updated_at=now, row_version=run.row_version + 1),
            expected_version=run.row_version,
        )
        uow.record(RunTimedOut(run_id=run.id, workspace_id=run.workspace_id))
        failed += 1
    return failed


def autopilot_tick(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    limit: int = 10,
    now: datetime | None = None,
) -> dict[RunId, tuple[TaskId, ...]]:
    """Evaluate active runs for ``project_id`` via ``orch_native.select_ready_tasks``."""
    active_runs = uow.repo(RunRepository).list_active_for_project(project_id)
    ready_by_run: dict[RunId, tuple[TaskId, ...]] = {}
    for run in active_runs:
        if run.emergency_stopped or run.status is not RunStatus.RUNNING:
            continue
        ready = schedule_ready_tasks(uow, run_id=run.id, limit=limit, now=now)
        if ready:
            ready_by_run[run.id] = ready
    return ready_by_run
