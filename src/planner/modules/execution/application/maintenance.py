"""Control-plane maintenance commands invoked by background services (zero CLI/Tokio inside DB tx)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, cast

from planner.kernel.actor import SYSTEM_PRINCIPAL_ID
from planner.kernel.errors import InternalError
from planner.kernel.ids import ProjectId, RunId, TaskId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.access.public import revoke_assignment_tokens
from planner.modules.execution.application.dispatch import schedule_ready_tasks
from planner.modules.execution.domain.events import LeaseExpired, RunTimedOut, TaskStalled
from planner.modules.execution.domain.models import (
    TERMINAL_TASK_STATUSES,
    Assignment,
    AssignmentState,
    Attempt,
    AttemptStage,
    AttemptState,
    RunStatus,
    RunTask,
    StageState,
    TaskStatus,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    ExecutionBundleRepository,
    RunRepository,
    RunTaskRepository,
)

__all__ = [
    "autopilot_tick",
    "detect_stalls",
    "enforce_timeouts",
    "expire_leases",
    "recover_interrupted_task",
]


def _confirmed_output(attempt: Attempt, stages: tuple[AttemptStage, ...]) -> bool:
    """Only sealed, acknowledged writes can be resumed at the next stage."""
    sealed = (attempt.output_payload or {}).get("sealed_outputs") or ()
    if not sealed or not attempt.output_digest or any(s.state is not StageState.SUCCEEDED for s in stages):
        return False
    last = cast("dict[str,Any]", sealed[-1])
    authors = [s for s in stages if s.stage_type == "agent_step"]
    return bool(
        authors
        and authors[-1].outcome_kind == "success"
        and str(authors[-1].id) == last.get("stage_record_id")
        and attempt.output_digest == last.get("manifest_digest")
    )


def recover_interrupted_task(
    uow: UnitOfWork, assignment: Assignment, *, now: datetime, stopped: AttemptState, dirty: bool = False
) -> tuple[RunTask, AttemptState]:
    """Use one recovery rule for lease loss, voluntary release and worker failure."""
    tasks = uow.repo(RunTaskRepository)
    attempts = uow.repo(AttemptRepository)
    task = tasks.get(assignment.task_id)
    attempt = attempts.get(assignment.attempt_id)
    if (
        task.current_attempt_id != assignment.attempt_id
        or task.fencing_epoch != assignment.fencing_token
        or task.status in TERMINAL_TASK_STATUSES
    ):
        return task, attempt.state
    next_task = replace(
        task, fencing_epoch=task.fencing_epoch + 1, last_activity_at=now, row_version=task.row_version + 1
    )
    waiting = task.status in {TaskStatus.AWAITING_DECISION, TaskStatus.MANUAL_PENDING}
    planned = task.plan_id is not None
    stages = tuple(attempts.list_stages(attempt.id))
    confirmed = (
        planned
        and not dirty
        and attempt.state is AttemptState.RUNNING
        and task.output_digest == attempt.output_digest
        and _confirmed_output(attempt, stages)
    )
    if waiting or confirmed:
        next_task = replace(
            next_task,
            status=task.status if waiting else TaskStatus.READY,
            required_host_id=assignment.host_id if planned else task.required_host_id,
        )
    else:
        uncertain = planned and (
            dirty
            or bool((attempt.output_payload or {}).get("sealed_outputs"))
            or any(
                st.stage_type == "agent_step" and st.state in {StageState.RUNNING, StageState.SUCCEEDED}
                for st in stages
            )
        )
        for st in stages:
            if st.state is StageState.RUNNING:
                attempts.save_stage(
                    replace(
                        st,
                        state=StageState.TIMED_OUT,
                        finished_at=now,
                        error_code="LEASE_LOST",
                        outcome_kind="runtime_error",
                    )
                )
        if attempt.state is AttemptState.RUNNING:
            attempt = replace(attempt, state=stopped, finished_at=now)
            attempts.save(attempt)
        limits = uow.repo(ExecutionBundleRepository).get(task.run_id).spec_document["limits"]
        exhausted = planned and task.attempt_count >= limits["max_attempts"]
        if uncertain or exhausted:
            next_task = replace(next_task, status=TaskStatus.BLOCKED, required_host_id=assignment.host_id)
        else:
            next_task = replace(
                next_task,
                status=TaskStatus.READY,
                current_attempt_id=None,
                output_digest=task.output_digest if task.carried_forward_from_task_id is not None else None,
            )
    tasks.save(next_task, expected_version=task.row_version)
    return next_task, attempt.state


def _revoke_tokens_if_available(uow: UnitOfWork, *, assignment_id: Any, now: datetime) -> None:
    try:
        revoke_assignment_tokens(uow, assignment_id=assignment_id, by=SYSTEM_PRINCIPAL_ID, now=now)
    except InternalError as exc:
        if exc.details.get("port") != "TokenRepository":
            raise


def expire_leases(uow: UnitOfWork, *, now: datetime, limit: int = 100) -> int:
    """Expire overdue assignment leases and advance task ``fencing_epoch`` so late workers are fenced."""
    assign_repo = uow.repo(AssignmentRepository)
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
        _revoke_tokens_if_available(uow, assignment_id=assignment.id, now=now)
        recover_interrupted_task(uow, assignment, now=now, stopped=AttemptState.TIMED_OUT)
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
    task_repo = uow.repo(RunTaskRepository)
    assign_repo = uow.repo(AssignmentRepository)
    overdue_runs = run_repo.list_overdue(now=now, limit=limit)
    failed = 0
    for run in overdue_runs:
        run_repo.save(
            replace(run, status=RunStatus.FAILED, updated_at=now, row_version=run.row_version + 1),
            expected_version=run.row_version,
        )
        for task in task_repo.list_for_run(run.id):
            active = assign_repo.active_for_task(task.id)
            if active is not None:
                assign_repo.save(
                    replace(
                        active,
                        state=AssignmentState.EXPIRED,
                        finished_at=now,
                        row_version=active.row_version + 1,
                    ),
                    expected_version=active.row_version,
                )
                _revoke_tokens_if_available(uow, assignment_id=active.id, now=now)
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
