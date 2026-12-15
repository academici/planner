"""Scheduling, leasing, fencing, stage execution, and ``orch_native.decide_advance`` orchestration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PreconditionFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import AttemptId, HostId, RunId, TaskId, WorkerId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.context.public import (
    PhaseBSubmission,
    StoredContextManifest,
    VerifiedFinalizationResult,
    finalize_context_manifest,
)
from planner.modules.execution.domain.events import (
    StageResultRecorded,
    StageStarted,
    TaskAdvanced,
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
    AttemptStage,
    AttemptState,
    DecisionRecord,
    RunStatus,
    RunTask,
    StageState,
    TaskStatus,
)
from planner.modules.execution.domain.orch_bridge import (
    AdvanceDecision,
    decide_advance,
    select_ready_tasks,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    BudgetRepository,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    RunRepository,
    RunTaskRepository,
)

__all__ = [
    "advance_task",
    "begin_stage",
    "claim_assignment",
    "finalize_stage_context",
    "heartbeat_assignment",
    "record_stage_result",
    "schedule_ready_tasks",
]

_ACTION_TO_STATUS: Mapping[str, TaskStatus] = {
    "run_stage": TaskStatus.EXECUTING,
    "accept": TaskStatus.ACCEPTED,
    "rework": TaskStatus.REWORK_REQUIRED,
    "new_attempt": TaskStatus.READY,
    "escalate": TaskStatus.AWAITING_DECISION,
    "fail": TaskStatus.FAILED,
    "integrate": TaskStatus.INTEGRATING,
    "done": TaskStatus.ACCEPTED,
}


def schedule_ready_tasks(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    limit: int | None = None,
) -> tuple[TaskId, ...]:
    """Select assignable tasks for ``run_id`` exclusively via ``orch_native.select_ready_tasks``."""
    run = uow.repo(RunRepository).get(run_id)
    if run.emergency_stopped or run.status is not RunStatus.RUNNING:
        return ()
    account = uow.repo(BudgetRepository).get_for_run(run_id)
    if account is not None and (account.available_tokens <= 0 or account.available_cost_microusd < 0):
        return ()

    task_repo = uow.repo(RunTaskRepository)
    tasks = task_repo.list_for_run(run_id)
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
    run = uow.repo(RunRepository).get(run_id)
    if run.emergency_stopped or run.status is not RunStatus.RUNNING:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            f"cannot claim task on run with status {run.status.value}",
            details={"run_id": str(run_id)},
        )
    account = uow.repo(BudgetRepository).get_for_run(run_id)
    if account is not None:
        check_budget_available(account, tokens=1)

    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(task_id)
    if task.run_id != run_id:
        raise PreconditionFailed(ErrorCode.INVALID_REFERENCE, "task does not belong to run")
    if task.status not in {TaskStatus.READY, TaskStatus.REWORK_REQUIRED}:
        raise Conflict(
            ErrorCode.INVALID_TRANSITION,
            f"task {task.display_key} is not claimable in status {task.status.value}",
            details={"task_id": str(task_id), "status": task.status.value},
        )
    assign_repo = uow.repo(AssignmentRepository)
    active = assign_repo.active_for_task(task_id)
    if active is not None:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            f"task {task.display_key} already has an active assignment",
            details={"assignment_id": str(active.id)},
        )

    next_token = task.fencing_epoch + 1
    attempt_id = AttemptId(ids.new_id())
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        attempt_no=task.attempt_count + 1,
        state=AttemptState.RUNNING,
        started_at=now,
    )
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
    lease = AssignmentLease(
        assignment_id=assignment.id,
        fencing_token=next_token,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=max(1, lease_ttl_seconds)),
    )
    updated_task = replace(
        task,
        status=TaskStatus.ASSIGNED,
        current_attempt_id=attempt_id,
        attempt_count=task.attempt_count + 1,
        fencing_epoch=next_token,
        last_activity_at=now,
        row_version=task.row_version + 1,
    )
    uow.repo(AttemptRepository).add(attempt)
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


def _verify_live_fencing(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    now: datetime,
) -> tuple[Assignment, AssignmentLease, RunTask]:
    assign_repo = uow.repo(AssignmentRepository)
    assignment = assign_repo.get(assignment_id)
    lease = assign_repo.get_lease(assignment_id)
    task = uow.repo(RunTaskRepository).get(assignment.task_id)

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
    if now > lease.expires_at:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "assignment lease has expired",
            details={
                "assignment_id": str(assignment_id),
                "expires_at": lease.expires_at.isoformat(),
            },
        )
    return assignment, lease, task


def heartbeat_assignment(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    now: datetime,
    lease_ttl_seconds: int = 300,
) -> AssignmentLease:
    """Renew an active assignment lease only for a live matching ``fencing_token``."""
    assignment, _lease, task = _verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    renewed = AssignmentLease(
        assignment_id=assignment.id,
        fencing_token=fencing_token,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=max(1, lease_ttl_seconds)),
    )
    uow.repo(AssignmentRepository).update_lease(renewed)
    updated_task = replace(task, last_activity_at=now, row_version=task.row_version + 1)
    uow.repo(RunTaskRepository).save(updated_task, expected_version=task.row_version)
    return renewed


def begin_stage(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    stage_id: str,
    stage_type: str,
    round_no: int,
    ids: IdGenerator,
    now: datetime,
) -> AttemptStage:
    """Record the start of a stage under an active fenced assignment."""
    assignment, _lease, task = _verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    run = uow.repo(RunRepository).get(assignment.run_id)
    if run.emergency_stopped or run.status not in ACTIVE_RUN_STATUSES:
        raise PreconditionFailed(ErrorCode.RUN_NOT_ACTIVE, "run is not active")

    stage = AttemptStage(
        id=ids.new_id(),
        run_id=assignment.run_id,
        task_id=assignment.task_id,
        attempt_id=assignment.attempt_id,
        stage_id=stage_id,
        stage_type=stage_type,
        round_no=round_no,
        state=StageState.RUNNING,
        fencing_token=fencing_token,
        started_at=now,
    )
    uow.repo(AttemptRepository).add_stage(stage)
    updated_task = replace(
        task,
        status=TaskStatus.EXECUTING,
        last_activity_at=now,
        row_version=task.row_version + 1,
    )
    uow.repo(RunTaskRepository).save(updated_task, expected_version=task.row_version)
    uow.record(
        StageStarted(
            run_id=assignment.run_id,
            workspace_id=run.workspace_id,
            task_id=assignment.task_id,
            attempt_id=assignment.attempt_id,
            stage_id=stage_id,
            fencing_token=fencing_token,
        )
    )
    return stage


def record_stage_result(  # noqa: PLR0913 - explicit stage result submission fields
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    stage_id: str,
    state: StageState,
    now: datetime,
    result_payload: Mapping[str, Any] | None = None,
    output_digest: str | None = None,
    error_code: str | None = None,
    complete_assignment: bool = False,
) -> AttemptStage:
    """Record a stage result, rejecting stale ``fencing_token`` and late/duplicate submissions."""
    assignment, _lease, task = _verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    run = uow.repo(RunRepository).get(assignment.run_id)
    if run.emergency_stopped or run.status not in ACTIVE_RUN_STATUSES:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            "cannot record stage result on an inactive run",
            details={"run_id": str(run.id), "status": run.status.value},
        )
    if task.status in TERMINAL_TASK_STATUSES:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "late RecordStageResult rejected: task is already terminal",
            details={"task_id": str(task.id), "status": task.status.value},
        )

    attempt_repo = uow.repo(AttemptRepository)
    stages = attempt_repo.list_stages(assignment.attempt_id)
    matching = [s for s in stages if s.stage_id == stage_id and s.fencing_token == fencing_token]
    if not matching:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"no running stage {stage_id!r} for assignment {assignment_id}",
            details={"stage_id": stage_id},
        )
    current_stage = matching[-1]
    if current_stage.state is not StageState.RUNNING:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            f"late RecordStageResult rejected: stage {stage_id!r} already {current_stage.state.value}",
            details={"stage_id": stage_id, "state": current_stage.state.value},
        )

    finished_stage = replace(
        current_stage,
        state=state,
        finished_at=now,
        result_payload=result_payload,
        error_code=error_code,
    )
    attempt_repo.save_stage(finished_stage)

    attempt = attempt_repo.get(assignment.attempt_id)
    if output_digest is not None or result_payload is not None:
        attempt_state = (
            AttemptState.SUCCEEDED if complete_assignment and state is StageState.SUCCEEDED else attempt.state
        )
        attempt_repo.save(
            replace(
                attempt,
                state=attempt_state,
                finished_at=now if complete_assignment else attempt.finished_at,
                output_digest=output_digest or attempt.output_digest,
                output_payload=result_payload if result_payload is not None else attempt.output_payload,
            )
        )

    if complete_assignment:
        uow.repo(AssignmentRepository).save(
            replace(
                assignment,
                state=AssignmentState.COMPLETED,
                finished_at=now,
                row_version=assignment.row_version + 1,
            ),
            expected_version=assignment.row_version,
        )

    updated_task = replace(
        task,
        output_digest=output_digest or task.output_digest,
        last_activity_at=now,
        row_version=task.row_version + 1,
    )
    uow.repo(RunTaskRepository).save(updated_task, expected_version=task.row_version)
    uow.record(
        StageResultRecorded(
            run_id=assignment.run_id,
            workspace_id=run.workspace_id,
            task_id=assignment.task_id,
            attempt_id=assignment.attempt_id,
            stage_id=stage_id,
            state=state.value,
            fencing_token=fencing_token,
        )
    )
    return finished_stage


def _build_orch_task_state(
    uow: UnitOfWork,
    *,
    run_status: RunStatus,
    run_kind: str,
    task: RunTask,
    extra_state: Mapping[str, Any] = {},
) -> dict[str, Any]:
    attempt_wire: dict[str, Any] | None = None
    if task.current_attempt_id is not None:
        attempt = uow.repo(AttemptRepository).get(task.current_attempt_id)
        attempt_wire = {"id": str(attempt.id), "state": attempt.state.value}

    scope_wire = (
        None
        if task.declared_write_scope is None
        else [{"mount": r["mount"], "pattern": r["pattern"]} for r in task.declared_write_scope]
    )
    state: dict[str, Any] = {
        "run": {"status": run_status.value, "kind": run_kind},
        "task": {
            "id": str(task.id),
            "display_key": task.display_key,
            "kind": task.kind.value,
            "status": task.status.value,
            "work_kind": task.work_kind,
            "review_mode": task.review_mode,
            "review_profile": task.review_profile,
            "declared_write_scope": scope_wire,
            "attempt_count": task.attempt_count,
            "check_fix_rounds": task.check_fix_rounds,
            "review_rounds": task.review_rounds,
            "row_version": task.row_version,
        },
        "attempt": attempt_wire,
        "output": None,
        "risk": None,
        "gate": None,
        "run_retries_used": None,
        "recheck_commits": None,
    }
    state.update(extra_state)
    return state


def finalize_stage_context(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    submission: PhaseBSubmission,
    now: datetime,
) -> tuple[StoredContextManifest, VerifiedFinalizationResult]:
    """Verify live assignment fencing before delegating Phase-B finalization to ``orch_native``."""
    _verify_live_fencing(uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now)
    return finalize_context_manifest(uow, submission, now=now)


def advance_task(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    task_id: TaskId,
    ids: IdGenerator,
    now: datetime,
    expected_state_version: int | None = None,
    policy_overrides: Mapping[str, Any] = {},
    extra_state: Mapping[str, Any] = {},
) -> tuple[AdvanceDecision, DecisionRecord, RunTask]:
    """Advance ``task_id`` exclusively via ``orch_native.decide_advance`` and persist the audit record."""
    run = uow.repo(RunRepository).get(run_id)
    bundle = uow.repo(ExecutionBundleRepository).get(run_id)
    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(task_id)
    if task.run_id != run_id:
        raise PreconditionFailed(ErrorCode.INVALID_REFERENCE, "task does not belong to run")

    expected_ver = task.row_version if expected_state_version is None else expected_state_version
    state = _build_orch_task_state(
        uow,
        run_status=run.status,
        run_kind=run.kind.value,
        task=task,
        extra_state=extra_state,
    )
    decision = decide_advance(
        state=state,
        workflow=bundle.workflow_definition,
        policy=dict(policy_overrides),
        now=now.isoformat(),
        expected_state_version=expected_ver,
    )
    record = DecisionRecord(
        id=ids.new_id(),
        run_id=run_id,
        task_id=task_id,
        expected_state_version=decision.expected_state_version,
        action=decision.action,
        advance_rule=decision.advance_rule,
        stage_id=decision.stage_id,
        round_no=decision.round_no,
        reason_codes=decision.reason_codes,
        blocking_code=decision.blocking_code,
        decided_at=now,
        decision_payload=decision.raw,
    )
    uow.repo(DecisionRecordRepository).add(record)

    next_status = _ACTION_TO_STATUS.get(decision.action, task.status)
    updated_task = replace(
        task,
        status=next_status,
        last_activity_at=now,
        row_version=task.row_version + 1,
    )
    task_repo.save(updated_task, expected_version=task.row_version)
    uow.record(
        TaskAdvanced(
            run_id=run_id,
            workspace_id=run.workspace_id,
            task_id=task_id,
            action=decision.action,
            advance_rule=decision.advance_rule,
        )
    )
    return decision, record, updated_task
