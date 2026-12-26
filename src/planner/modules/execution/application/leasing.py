"""Task scheduling, assignment claiming, live fencing checks, and lease heartbeats."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import AttemptId, HostId, RunId, TaskId, WorkerId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.application.runs import (
    enforce_adhoc_task_no_plan_bypass,
    has_adhoc_plan_conflict,
)
from planner.modules.execution.domain.events import (
    TaskAssigned,
)
from planner.modules.execution.domain.governance import check_budget_available
from planner.modules.execution.domain.models import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_TASK_STATUSES,
    Assignment,
    AssignmentLease,
    AssignmentState,
    Attempt,
    AttemptState,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    TaskStatus,
)
from planner.modules.execution.domain.orch_bridge import (
    select_ready_tasks,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    BudgetRepository,
    RunRepository,
    RunTaskRepository,
)

MAX_LEASE_TTL_SECONDS = 3600


def _require_run_not_expired(run: Run, *, now: datetime) -> None:
    if run.deadline_at is not None and now >= run.deadline_at:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            "run deadline has elapsed",
            details={"run_id": str(run.id), "deadline_at": run.deadline_at.isoformat()},
        )


def schedule_ready_tasks(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    limit: int | None = None,
    host_id: HostId | None = None,
    now: datetime | None = None,
) -> tuple[TaskId, ...]:
    """Select assignable tasks for ``run_id`` exclusively via ``orch_native.select_ready_tasks``."""
    run = uow.repo(RunRepository).get(run_id)
    if run.emergency_stopped or run.status is not RunStatus.RUNNING:
        return ()
    if now is not None and run.deadline_at is not None and now >= run.deadline_at:
        return ()
    account = uow.repo(BudgetRepository).get_for_run(run_id)
    if account is not None and (account.available_tokens <= 0 or account.available_cost_microusd < 0):
        return ()

    task_repo = uow.repo(RunTaskRepository)
    tasks = task_repo.list_for_run(run_id)
    if run.kind is RunKind.ADHOC:
        tasks = tuple(t for t in tasks if not has_adhoc_plan_conflict(uow, project_id=run.project_id, task=t))
        if not tasks:
            return ()

    edges = task_repo.edges_for_run(run_id)
    in_flight = [
        t
        for t in tasks
        if t.status
        in {
            TaskStatus.ASSIGNED,
            TaskStatus.EXECUTING,
            TaskStatus.CHECKING,
            TaskStatus.REVIEWING,
            TaskStatus.INTEGRATING,
        }
    ]
    scheduling_input: dict[str, Any] = {
        "run_status": run.status.value,
        "max_units": run.max_units,
        "tasks": [t.to_scheduling_wire() for t in tasks],
        "edges": [e.to_wire() for e in edges],
        "in_flight": [t.to_scheduling_wire() for t in in_flight],
    }
    if host_id is not None:
        scheduling_input["eligible_ids"] = [str(t.id) for t in tasks if t.required_host_id in (None, host_id)]
    # A worker awaiting a decision or resuming a sealed candidate retains its write
    # footprint without consuming a compute slot. Other runs can still use disjoint paths.
    pending = [
        t
        for t in tasks
        if t.current_attempt_id and t.status not in TERMINAL_TASK_STATUSES and t not in in_flight
    ]
    if run.kind is RunKind.PLAN:
        for other in uow.repo(RunRepository).list_active_for_project(run.project_id):
            if other.id != run.id:
                pending.extend(
                    t
                    for t in task_repo.list_for_run(other.id)
                    if t.current_attempt_id and t.status not in TERMINAL_TASK_STATUSES
                )
    scheduling_input["pending_scopes"] = [t.to_scheduling_wire() for t in pending]
    chosen_ids = select_ready_tasks(scheduling_input, limit=limit)
    return tuple(TaskId(UUID(raw_id)) for raw_id in chosen_ids)


def claim_assignment(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    task_id: TaskId,
    worker_id: WorkerId,
    host_id: HostId,
    ids: IdGenerator,
    now: datetime,
    lease_ttl_seconds: int = 300,
) -> tuple[Assignment, AssignmentLease, Attempt, RunTask]:
    """Issue a fenced worker assignment and monotonic ``fencing_token`` for ``task_id``."""
    runs = uow.repo(RunRepository)
    runs.lock_dispatch(runs.get(run_id).project_id)
    run = runs.get(run_id)
    if run.emergency_stopped or run.status is not RunStatus.RUNNING:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            f"cannot claim task on run with status {run.status.value}",
            details={"run_id": str(run_id)},
        )
    _require_run_not_expired(run, now=now)
    account = uow.repo(BudgetRepository).get_for_run(run_id)
    if account is not None:
        check_budget_available(account, tokens=1)

    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(task_id)
    if task.run_id != run_id:
        raise ValidationFailed(ErrorCode.INVALID_REFERENCE, "task does not belong to run")
    if task.status not in {TaskStatus.READY, TaskStatus.REWORK_REQUIRED}:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"task {task.display_key} is not claimable in status {task.status.value}",
            details={"task_id": str(task_id), "status": task.status.value},
        )
    enforce_adhoc_task_no_plan_bypass(uow, run=run, task=task)

    assign_repo = uow.repo(AssignmentRepository)
    active = assign_repo.active_for_task(task_id)
    if active is not None:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            f"task {task.display_key} already has an active assignment",
            details={"assignment_id": str(active.id)},
        )

    selectable = schedule_ready_tasks(uow, run_id=run_id, host_id=host_id, now=now)
    if task_id not in selectable:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"task {task.display_key} is not selectable by orch-py scheduling",
            details={"task_id": str(task_id), "display_key": task.display_key},
        )

    next_token = task.fencing_epoch + 1
    attempt_repo = uow.repo(AttemptRepository)
    existing_attempt: Attempt | None = None
    if task.current_attempt_id is not None:
        candidate = attempt_repo.get(task.current_attempt_id)
        if candidate.state is AttemptState.RUNNING:
            existing_attempt = candidate

    if existing_attempt is not None:
        attempt = existing_attempt
        attempt_id = existing_attempt.id
        next_attempt_count = task.attempt_count
    else:
        attempt_id = AttemptId(ids.new_id())
        next_attempt_count = task.attempt_count + 1
        attempt = Attempt(
            id=attempt_id,
            run_id=run_id,
            task_id=task_id,
            attempt_no=next_attempt_count,
            state=AttemptState.RUNNING,
            started_at=now,
        )
        attempt_repo.add(attempt)

    assignment = Assignment(
        id=ids.new_id(),
        workspace_id=run.workspace_id,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        worker_id=worker_id,
        host_id=host_id,
        fencing_token=next_token,
        state=AssignmentState.ACTIVE,
        claimed_at=now,
    )
    bounded_ttl = min(MAX_LEASE_TTL_SECONDS, max(1, lease_ttl_seconds))
    lease = AssignmentLease(
        assignment_id=assignment.id,
        fencing_token=next_token,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=bounded_ttl),
    )
    updated_task = replace(
        task,
        status=TaskStatus.ASSIGNED,
        current_attempt_id=attempt_id,
        attempt_count=next_attempt_count,
        fencing_epoch=next_token,
        last_activity_at=now,
        row_version=task.row_version + 1,
    )
    assign_repo.add(assignment, lease)
    task_repo.save(updated_task, expected_version=task.row_version)
    uow.record(
        TaskAssigned(
            run_id=run_id,
            workspace_id=run.workspace_id,
            task_id=task_id,
            assignment_id=assignment.id,
            fencing_token=next_token,
        )
    )
    return assignment, lease, attempt, updated_task


def verify_live_fencing(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    now: datetime,
) -> tuple[Assignment, AssignmentLease, RunTask, Run]:
    assign_repo = uow.repo(AssignmentRepository)
    assignment = assign_repo.get(assignment_id)
    lease = assign_repo.get_lease(assignment_id)
    task = uow.repo(RunTaskRepository).get(assignment.task_id)
    run = uow.repo(RunRepository).get(assignment.run_id)

    if assignment.state is not AssignmentState.ACTIVE:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            f"assignment {assignment_id} is no longer active ({assignment.state.value})",
            details={
                "assignment_id": str(assignment_id),
                "state": assignment.state.value,
                "fencing_token": fencing_token,
            },
        )
    if fencing_token != assignment.fencing_token or fencing_token != task.fencing_epoch:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "stale fencing_token rejected",
            details={
                "assignment_id": str(assignment_id),
                "supplied_fencing_token": fencing_token,
                "current_fencing_token": task.fencing_epoch,
            },
        )
    if now >= lease.expires_at:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "assignment lease has expired",
            details={
                "assignment_id": str(assignment_id),
                "expires_at": lease.expires_at.isoformat(),
            },
        )
    if run.emergency_stopped or run.status not in ACTIVE_RUN_STATUSES:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            "run is not active",
            details={"run_id": str(run.id), "status": run.status.value},
        )
    _require_run_not_expired(run, now=now)
    return assignment, lease, task, run


def heartbeat_assignment(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    now: datetime,
    lease_ttl_seconds: int = 300,
) -> AssignmentLease:
    """Renew an active assignment lease only for a live matching ``fencing_token``."""
    assignment, _lease, task, _run = verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    bounded_ttl = min(MAX_LEASE_TTL_SECONDS, max(1, lease_ttl_seconds))
    renewed = AssignmentLease(
        assignment_id=assignment.id,
        fencing_token=fencing_token,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=bounded_ttl),
    )
    uow.repo(AssignmentRepository).update_lease(renewed)
    updated_task = replace(task, last_activity_at=now, row_version=task.row_version + 1)
    uow.repo(RunTaskRepository).save(updated_task, expected_version=task.row_version)
    return renewed
