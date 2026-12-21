"""Scheduling, leasing, fencing, stage execution, and ``orch_native.decide_advance`` orchestration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Final, cast
from uuid import UUID, uuid5

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import AttemptId, EntityId, HostId, RunId, TaskId, WorkerId
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.context.public import (
    PhaseBSubmission,
    StoredContextManifest,
    VerifiedFinalizationResult,
    finalize_context_manifest,
    get_context_manifest,
)
from planner.modules.execution.application.runs import (
    enforce_adhoc_task_no_plan_bypass,
    has_adhoc_plan_conflict,
)
from planner.modules.execution.domain.events import (
    DecisionRequested,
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
    CheckExecution,
    DecisionRecord,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    StageState,
    TaskKind,
    TaskStatus,
    thaw_json,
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
    CheckExecutionRepository,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    InboxRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.planning.public import get_revision_specification

__all__ = [
    "advance_task",
    "begin_stage",
    "claim_assignment",
    "finalize_stage_context",
    "heartbeat_assignment",
    "record_stage_result",
    "schedule_ready_tasks",
    "stale_check_ids_for_task",
]

_CHECK_UUID_NS: Final = UUID("4e86a93f-9d60-4f88-9f97-4f8b92e15b4c")


def _manual_check_request_uuid(task_id: TaskId, decision: AdvanceDecision) -> UUID:
    """Resolve the UUID identifier of a blocking manual check for DecisionRequested events."""
    for ref in decision.cause_refs:
        if ref.kind == "check":
            try:
                return UUID(ref.id)
            except ValueError:
                pass
    return uuid5(_CHECK_UUID_NS, f"{task_id}:{decision.stage_id or 'manual'}")


_ACTION_TO_STATUS: Mapping[str, TaskStatus] = {
    "run_stage": TaskStatus.EXECUTING,
    "accept": TaskStatus.ACCEPTED,
    "rework": TaskStatus.REWORK_REQUIRED,
    "create_followups": TaskStatus.AWAITING_DECISION,
    "new_attempt": TaskStatus.READY,
    "wait_for": TaskStatus.AWAITING_DECISION,
    "escalate": TaskStatus.AWAITING_DECISION,
    "fail": TaskStatus.FAILED,
    "integrate": TaskStatus.INTEGRATING,
    "done": TaskStatus.ACCEPTED,
}

_ATTEMPT_STATE_TO_ORCH: Mapping[AttemptState, str] = {
    AttemptState.RUNNING: "running",
    AttemptState.SUCCEEDED: "completed",
    AttemptState.TIMED_OUT: "ownership_lost",
    AttemptState.FAILED: "abandoned",
    AttemptState.CANCELLED: "abandoned",
}

_STAGE_STATE_TO_ORCH: Mapping[StageState, str] = {
    StageState.RUNNING: "running",
    StageState.SUCCEEDED: "completed",
    StageState.FAILED: "failed",
    StageState.CANCELLED: "interrupted",
    StageState.TIMED_OUT: "interrupted",
}

_VALID_ORCH_OUTCOME_KINDS: Final = frozenset(
    {
        "success",
        "checks_failed",
        "checks_error",
        "checks_unknown",
        "manual_pending",
        "tree_changed",
        "verdict_green",
        "verdict_attention",
        "verdict_red",
        "question",
        "blocked",
        "write_scope_violation",
        "result_invalid",
        "runtime_error",
        "conflict",
        "approval_required",
        "outcome_unknown",
        "held",
        "accepted",
        "not_acceptable",
        "cancelled",
    }
)

_AUTHORITATIVE_STATE_KEYS: Final = frozenset(
    {
        "run",
        "task",
        "attempt",
        "history",
        "output",
        "checks",
        "reviews",
        "open_requests",
        "gate",
        "run_retries_used",
    }
)

_GATE_TASK_KINDS: Final = frozenset(
    {
        TaskKind.ITEM_GATE,
        TaskKind.PHASE_GATE,
        TaskKind.GROUP_REVIEW,
        TaskKind.PLAN_ACCEPTANCE,
    }
)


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


def _verify_live_fencing(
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
    assignment, _lease, task, _run = _verify_live_fencing(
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


def _find_workflow_stage(workflow: Mapping[str, Any], stage_id: str) -> Mapping[str, Any] | None:
    raw_stages = workflow.get("stages", ())
    for item in cast("Sequence[Mapping[str, Any]]", raw_stages):
        if item.get("id") == stage_id:
            return item
    return None


def _validate_stage_decision(
    uow: UnitOfWork,
    *,
    assignment: Assignment,
    task: RunTask,
    attempt: Attempt,
    stage_id: str,
    round_no: int,
    decision_id: UUID | None,
    expected_state_version: int | None,
) -> DecisionRecord:
    decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
    if not decisions:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            "begin_stage requires an authoritative orch-py run_stage decision",
            details={"task_id": str(task.id), "stage_id": stage_id},
        )
    latest = decisions[-1]
    if decision_id is not None and latest.id != decision_id:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "supplied decision_id is stale or does not match the latest decision",
            details={"supplied_decision_id": str(decision_id), "latest_decision_id": str(latest.id)},
        )
    if latest.run_id != assignment.run_id or latest.action != "run_stage":
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"latest orch-py decision action is {latest.action!r}, not 'run_stage'",
            details={"decision_id": str(latest.id), "action": latest.action},
        )
    if latest.attempt_id != assignment.attempt_id:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "orch-py decision does not belong to the active attempt",
            details={
                "decision_id": str(latest.id),
                "decision_attempt_id": None if latest.attempt_id is None else str(latest.attempt_id),
                "assignment_attempt_id": str(assignment.attempt_id),
            },
        )
    expected_post_version = (
        latest.resulting_state_version
        if latest.resulting_state_version is not None
        else latest.expected_state_version + 1
    )
    if task.row_version != expected_post_version:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "orch-py decision is stale: task state changed after the decision was recorded",
            details={
                "decision_id": str(latest.id),
                "decision_state_version": expected_post_version,
                "current_task_version": task.row_version,
            },
        )
    if expected_state_version is not None and latest.expected_state_version != expected_state_version:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "decision expected_state_version mismatch",
            details={"expected": expected_state_version, "actual": latest.expected_state_version},
        )
    if latest.decided_at < attempt.started_at:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "latest orch-py decision predates the active attempt",
            details={"decision_id": str(latest.id)},
        )
    decided_round = latest.round_no if latest.round_no is not None else 1
    if latest.stage_id != stage_id or decided_round != round_no:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            (
                f"stage ({stage_id!r}, round {round_no}) does not match orch-py decision "
                f"({latest.stage_id!r}, round {decided_round})"
            ),
            details={
                "requested_stage_id": stage_id,
                "decided_stage_id": latest.stage_id,
                "requested_round_no": round_no,
                "decided_round_no": decided_round,
            },
        )
    return latest


def begin_stage(  # noqa: PLR0913 - explicit stage start parameters
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    stage_id: str,
    stage_type: str,
    round_no: int,
    ids: IdGenerator,
    now: datetime,
    decision_id: UUID | None = None,
    expected_state_version: int | None = None,
) -> AttemptStage:
    """Record the start of a stage strictly authorized by the latest unconsumed ``orch-py`` decision."""
    assignment, _lease, task, run = _verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    enforce_adhoc_task_no_plan_bypass(uow, run=run, task=task)
    if task.status in TERMINAL_TASK_STATUSES:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "cannot start stage on terminal task",
            details={"task_id": str(task.id), "status": task.status.value},
        )
    if task.current_attempt_id != assignment.attempt_id:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "assignment attempt is not the task's active attempt",
            details={"assignment_id": str(assignment_id)},
        )
    open_inbox = [
        req for req in uow.repo(InboxRepository).list_open_for_run(task.run_id) if req.task_id == task.id
    ]
    blocked_statuses = {TaskStatus.AWAITING_DECISION, TaskStatus.BLOCKED, TaskStatus.MANUAL_PENDING}
    if task.status in blocked_statuses or open_inbox:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "cannot start stage while task is blocked or awaiting an inbox decision",
            details={
                "task_id": str(task.id),
                "status": task.status.value,
                "open_requests": len(open_inbox),
            },
        )

    attempt_repo = uow.repo(AttemptRepository)
    attempt = attempt_repo.get(assignment.attempt_id)
    latest_decision = _validate_stage_decision(
        uow,
        assignment=assignment,
        task=task,
        attempt=attempt,
        stage_id=stage_id,
        round_no=round_no,
        decision_id=decision_id,
        expected_state_version=expected_state_version,
    )

    bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
    stage_def = _find_workflow_stage(bundle.workflow_definition, stage_id)
    if stage_def is None or stage_def.get("stage_type") != stage_type:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"stage_type {stage_type!r} does not match workflow definition for {stage_id!r}",
            details={
                "stage_id": stage_id,
                "requested_stage_type": stage_type,
                "expected_stage_type": None if stage_def is None else stage_def.get("stage_type"),
            },
        )

    all_task_stages = attempt_repo.list_stages_for_task(task.id)
    if any(s.decision_id == latest_decision.id for s in all_task_stages):
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "orch-py run_stage decision has already been executed",
            details={"decision_id": str(latest_decision.id), "stage_id": stage_id},
        )

    attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
    if any(s.state is StageState.RUNNING for s in attempt_stages):
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            "another stage is already running for this attempt",
            details={"attempt_id": str(assignment.attempt_id)},
        )
    if any(s.finished_at is not None and s.finished_at > latest_decision.decided_at for s in attempt_stages):
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "decision is stale: a stage finished after this decision was issued",
            details={"decision_id": str(latest_decision.id)},
        )

    is_repeat = any(s.stage_id == stage_id and s.round_no == round_no for s in attempt_stages)
    mode = "retry" if is_repeat or round_no > 1 else "normal"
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
        seq=len(attempt_stages) + 1,
        mode=mode,
        decision_id=latest_decision.id,
    )
    attempt_repo.add_stage(stage)
    next_task_status = (
        TaskStatus.CHECKING
        if stage_type == "run_checks"
        else (TaskStatus.REVIEWING if stage_type == "agent_review" else TaskStatus.EXECUTING)
    )
    updated_task = replace(
        task,
        status=next_task_status,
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


_GATE_STAGE_TYPES: Final = frozenset({"acceptance_gate", "phase_gate", "plan_acceptance"})
_ALLOWED_OUTCOMES_BY_STAGE_TYPE: Final[Mapping[str, frozenset[str]]] = {
    "agent_review": frozenset(
        {"verdict_green", "verdict_attention", "verdict_red", "result_invalid", "runtime_error", "cancelled"}
    ),
    "run_checks": frozenset(
        {
            "success",
            "checks_failed",
            "checks_error",
            "checks_unknown",
            "manual_pending",
            "tree_changed",
            "result_invalid",
            "runtime_error",
            "cancelled",
        }
    ),
}
_EXCLUSIVE_STAGE_OUTCOMES: Final = frozenset(
    {
        "accepted",
        "not_acceptable",
        "verdict_green",
        "verdict_attention",
        "verdict_red",
        "checks_failed",
        "checks_error",
    }
)


def _default_outcome_kind(
    *,
    stage_type: str,
    state: StageState,
    result_payload: Mapping[str, Any] | None,
    error_code: str | None,
) -> str:
    if state is StageState.CANCELLED:
        return "cancelled"
    if state is StageState.TIMED_OUT:
        return "runtime_error"
    if state is StageState.FAILED:
        if stage_type == "run_checks":
            return "checks_error" if error_code and "ERROR" in error_code.upper() else "checks_failed"
        return "not_acceptable" if stage_type in _GATE_STAGE_TYPES else "runtime_error"
    if stage_type == "agent_review":
        raw_verdict = (result_payload or {}).get("verdict")
        verdict_map = {
            "green": "verdict_green",
            "attention": "verdict_attention",
            "red": "verdict_red",
        }
        return (
            verdict_map.get(raw_verdict.strip().lower(), "result_invalid")
            if isinstance(raw_verdict, str)
            else "result_invalid"
        )
    if stage_type in _GATE_STAGE_TYPES:
        return "not_acceptable" if (result_payload or {}).get("accepted") is False else "accepted"
    return "success"


def _validate_explicit_outcome_kind(
    *,
    stage_type: str,
    state: StageState,
    derived: str,
    explicit: str,
    result_payload: Mapping[str, Any] | None,
) -> str:
    if explicit not in _VALID_ORCH_OUTCOME_KINDS:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"invalid outcome_kind {explicit!r}",
            details={"field": "outcome_kind"},
        )
    if state is StageState.CANCELLED and explicit != "cancelled":
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"outcome_kind {explicit!r} is incompatible with cancelled stage state",
            details={"field": "outcome_kind", "state": state.value},
        )
    if state is StageState.TIMED_OUT and explicit not in {"runtime_error", "outcome_unknown"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"outcome_kind {explicit!r} is incompatible with timed_out stage state",
            details={"field": "outcome_kind", "state": state.value},
        )
    if state is StageState.FAILED and explicit in {"success", "accepted", "verdict_green", "manual_pending"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"outcome_kind {explicit!r} cannot be used with failed stage state",
            details={"field": "outcome_kind", "state": state.value},
        )
    allowed_set = (
        frozenset({"accepted", "not_acceptable", "result_invalid", "runtime_error", "cancelled"})
        if stage_type in _GATE_STAGE_TYPES
        else _ALLOWED_OUTCOMES_BY_STAGE_TYPE.get(stage_type)
    )
    if allowed_set is not None and explicit not in allowed_set:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"outcome_kind {explicit!r} is invalid for {stage_type}",
            details={"field": "outcome_kind", "stage_type": stage_type},
        )
    if allowed_set is None and explicit in _EXCLUSIVE_STAGE_OUTCOMES:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"outcome_kind {explicit!r} is invalid for {stage_type}",
            details={"field": "outcome_kind", "stage_type": stage_type},
        )
    strict_match = (
        {"verdict_green", "verdict_attention", "verdict_red"}
        if stage_type == "agent_review"
        else {"accepted", "not_acceptable"}
    )
    if explicit in strict_match and explicit != derived:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            (
                f"explicit outcome_kind {explicit!r} conflicts with stage payload "
                f"(verdict={(result_payload or {}).get('verdict')!r})"
            ),
            details={"field": "outcome_kind", "derived": derived, "explicit": explicit},
        )
    return explicit


def _derive_outcome_kind(
    *,
    stage_type: str,
    state: StageState,
    result_payload: Mapping[str, Any] | None,
    error_code: str | None,
    explicit_outcome_kind: str | None,
) -> str:
    derived = _default_outcome_kind(
        stage_type=stage_type,
        state=state,
        result_payload=result_payload,
        error_code=error_code,
    )
    if explicit_outcome_kind is None:
        return derived
    return _validate_explicit_outcome_kind(
        stage_type=stage_type,
        state=state,
        derived=derived,
        explicit=explicit_outcome_kind,
        result_payload=result_payload,
    )


def _is_valid_output_stage_result(
    *,
    stage_type: str,
    state: StageState,
    resolved_outcome: str,
) -> bool:
    if state is not StageState.SUCCEEDED:
        return False
    if stage_type == "agent_step":
        return resolved_outcome == "success"
    if stage_type == "agent_review":
        return resolved_outcome in {"verdict_green", "verdict_attention", "verdict_red"}
    if stage_type in {"acceptance_gate", "phase_gate", "plan_acceptance"}:
        return resolved_outcome == "accepted"
    return False


def _frozen_manual_check_keys(uow: UnitOfWork, task: RunTask) -> frozenset[str]:
    """Return task-bound check keys defined as ``kind='manual'`` in the frozen revision specification."""
    if task.revision_id is None or not task.checks:
        return frozenset()
    spec = get_revision_specification(uow, task.revision_id)
    task_check_set = set(task.checks)
    manual_keys: set[str] = set()
    for chk in spec.checks:
        if chk.kind.value != "manual":
            continue
        full_key = f"{chk.owner}:{chk.key}" if chk.owner else chk.key
        if full_key in task_check_set:
            manual_keys.add(full_key)
        elif chk.owner == task.display_key and chk.key in task_check_set:
            manual_keys.add(chk.key)
    return frozenset(manual_keys)


def _stage_mentions_check_key(st: AttemptStage, check_key: str) -> bool:
    if st.result_payload is None:
        return False
    raw_checks = st.result_payload.get("checks")
    if not isinstance(raw_checks, Sequence) or isinstance(raw_checks, (str, bytes)):
        return False
    return any(
        isinstance(item, Mapping)
        and str(cast("Mapping[str, Any]", item).get("check_key", "")).strip() == check_key
        for item in cast("Sequence[object]", raw_checks)
    )


def stale_check_ids_for_task(
    attempt_repo: AttemptRepository,
    task: RunTask,
    check_records: Sequence[CheckExecution],
) -> set[UUID]:
    """Return ``CheckExecution`` UUIDs from old attempts, pre-output checks, or changed trees."""
    if not check_records:
        return set()
    all_stages = attempt_repo.list_stages_for_task(task.id)
    check_stages = [st for st in all_stages if st.stage_type == "run_checks"]
    if not check_stages:
        return set()
    current_stages = (
        [st for st in all_stages if st.attempt_id == task.current_attempt_id]
        if task.current_attempt_id is not None
        else []
    )
    attempt_start = min((st.started_at for st in current_stages), default=None)
    latest_output_stage = max(
        (
            st
            for st in current_stages
            if st.stage_type == "agent_step"
            and st.state is StageState.SUCCEEDED
            and st.outcome_kind == "success"
        ),
        key=lambda st: st.seq,
        default=None,
    )
    latest_output_seq = latest_output_stage.seq if latest_output_stage is not None else 0
    output_cutoff = (
        (latest_output_stage.finished_at or latest_output_stage.started_at)
        if latest_output_stage is not None
        else None
    )

    fresh_check_stages: list[AttemptStage] = []
    stale_check_stages: list[tuple[AttemptStage, bool, bool, bool]] = []
    for st in check_stages:
        is_old_attempt = task.current_attempt_id is None or st.attempt_id != task.current_attempt_id
        is_before_latest_output = not is_old_attempt and latest_output_seq > 0 and st.seq < latest_output_seq
        is_tree_changed = st.outcome_kind == "tree_changed" or (
            st.result_payload is not None and st.result_payload.get("tree_changed") is True
        )
        if is_old_attempt or is_before_latest_output or is_tree_changed:
            stale_check_stages.append((st, is_old_attempt, is_before_latest_output, is_tree_changed))
        else:
            fresh_check_stages.append(st)

    stale_ids: set[UUID] = set()
    for chk in check_records:
        if any(chk.id == uuid5(st.id, chk.check_key) for st in fresh_check_stages):
            continue
        if any(
            chk.id == uuid5(st.id, chk.check_key)
            and (is_old_attempt or is_before_latest_output or chk.outcome == "passed")
            for st, is_old_attempt, is_before_latest_output, _is_tree_changed in stale_check_stages
        ):
            stale_ids.add(chk.id)
            continue
        if output_cutoff is not None and chk.recorded_at < output_cutoff:
            stale_ids.add(chk.id)
            continue
        if attempt_start is not None and chk.recorded_at < attempt_start:
            stale_ids.add(chk.id)
            continue
        matching_fresh = [st for st in fresh_check_stages if _stage_mentions_check_key(st, chk.check_key)]
        if matching_fresh:
            fresh_cutoff = max(st.finished_at or st.started_at for st in matching_fresh)
            if chk.recorded_at < fresh_cutoff:
                stale_ids.add(chk.id)
        elif any(
            (is_old_attempt or is_before_latest_output or chk.outcome == "passed")
            and (_stage_mentions_check_key(st, chk.check_key) or task.current_attempt_id is None)
            for st, is_old_attempt, is_before_latest_output, _is_tree_changed in stale_check_stages
        ):
            stale_ids.add(chk.id)
    return stale_ids


def _parse_stage_check_items(
    uow: UnitOfWork,
    *,
    stage: AttemptStage,
    task: RunTask,
    state: StageState,
    explicit_checks: Sequence[Any],
    now: datetime,
    ids: IdGenerator | None,
) -> tuple[list[CheckExecution], dict[str, str], frozenset[str] | None]:
    validated: list[CheckExecution] = []
    by_key: dict[str, str] = {}
    manual_keys: frozenset[str] | None = None
    for idx, raw in enumerate(explicit_checks):
        if not isinstance(raw, Mapping):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"checks[{idx}] must be an object")
        item = cast("Mapping[str, Any]", raw)
        check_key = str(item.get("check_key", "")).strip()
        outcome = str(item.get("outcome", "")).strip()
        if not check_key or outcome not in {"passed", "failed", "error", "manual_pending"}:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"checks[{idx}] requires non-empty check_key and valid outcome",
            )
        if check_key not in task.checks or check_key in by_key:
            raise ValidationFailed(ErrorCode.INVALID_REFERENCE, "Unknown or duplicate check key")
        expected_exec_id = uuid5(stage.id, check_key)
        if "check_execution_id" in item:
            raw_exec_id = item["check_execution_id"]
            if not isinstance(raw_exec_id, str):
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"checks[{idx}].check_execution_id must be a UUID string",
                    details={"field": "checks"},
                )
            try:
                supplied_exec_id = UUID(raw_exec_id)
            except ValueError:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"checks[{idx}].check_execution_id must be a valid UUID",
                    details={"field": "checks"},
                ) from None
            if supplied_exec_id != expected_exec_id:
                raise ValidationFailed(
                    ErrorCode.INVALID_REFERENCE,
                    f"foreign or stale check_execution_id for check {check_key!r}",
                    details={"field": "checks", "check_key": check_key},
                )
        status = str(item.get("status", "")).strip()
        if state is not StageState.SUCCEEDED and (outcome == "manual_pending" or status == "manual_pending"):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"check {check_key!r} cannot report 'manual_pending' on {state.value} stage state",
                details={"field": "checks", "check_key": check_key, "state": state.value},
            )
        if manual_keys is None:
            manual_keys = _frozen_manual_check_keys(uow, task)
        if outcome == "manual_pending":
            if check_key not in manual_keys:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    (
                        f"check {check_key!r} is not a manual check defined for task "
                        f"{task.display_key} in the frozen specification"
                    ),
                    details={"field": "checks", "check_key": check_key},
                )
            by_key[check_key] = "manual_pending"
            continue
        if check_key in manual_keys:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                (
                    f"manual check {check_key!r} cannot be resolved by worker with outcome {outcome!r}; "
                    "only 'manual_pending' is permitted"
                ),
                details={"field": "checks", "check_key": check_key, "outcome": outcome},
            )
        raw_spec_id = item.get("check_spec_id")
        spec_id = None if raw_spec_id is None else EntityId(UUID(str(raw_spec_id)))
        rec_id = expected_exec_id if "check_execution_id" in item or ids is None else ids.new_id()
        validated.append(
            CheckExecution(
                id=rec_id,
                workspace_id=task.workspace_id,
                run_id=task.run_id,
                task_id=task.id,
                revision_id=task.revision_id,
                check_spec_id=spec_id,
                check_key=check_key,
                outcome=outcome,
                recorded_at=now,
            )
        )
        by_key[check_key] = outcome
    return validated, by_key, manual_keys


def _record_stage_checks(
    uow: UnitOfWork,
    *,
    stage: AttemptStage,
    task: RunTask,
    state: StageState,
    resolved_outcome: str,
    result_payload: Mapping[str, Any] | None,
    now: datetime,
    ids: IdGenerator | None,
) -> None:
    if stage.stage_type != "run_checks":
        return
    check_repo = uow.repo(CheckExecutionRepository)
    has_checks_field = result_payload is not None and "checks" in result_payload
    explicit_checks = None if not has_checks_field or result_payload is None else result_payload.get("checks")
    if has_checks_field and (
        not isinstance(explicit_checks, Sequence) or isinstance(explicit_checks, (str, bytes, Mapping))
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "run_checks result_payload.checks must be a list of check execution objects",
            details={"field": "checks"},
        )

    validated: list[CheckExecution] = []
    by_key: dict[str, str] = {}
    manual_keys: frozenset[str] | None = None
    if explicit_checks is not None:
        validated, by_key, manual_keys = _parse_stage_check_items(
            uow,
            stage=stage,
            task=task,
            state=state,
            explicit_checks=cast("Sequence[Any]", explicit_checks),
            now=now,
            ids=ids,
        )

    if resolved_outcome == "manual_pending":
        if state is not StageState.SUCCEEDED:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"outcome_kind 'manual_pending' cannot be used with {state.value} stage state",
                details={"field": "outcome_kind", "state": state.value},
            )
        if manual_keys is None:
            manual_keys = _frozen_manual_check_keys(uow, task)
        if not any(ck in manual_keys and outcome == "manual_pending" for ck, outcome in by_key.items()):
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE,
                (
                    "run_checks cannot report manual_pending without a pending manual check "
                    "from the frozen specification"
                ),
                details={"task_key": task.display_key},
            )

    tree_changed = resolved_outcome == "tree_changed" or (
        result_payload is not None and result_payload.get("tree_changed") is True
    )
    worktree_dirty = result_payload is not None and result_payload.get("worktree_dirty") is True
    if state is StageState.SUCCEEDED and (tree_changed or worktree_dirty):
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "run_checks cannot succeed on a dirty or changed tree",
            details={"task_key": task.display_key},
        )
    if state is StageState.SUCCEEDED and task.checks:
        missing_or_failed = [
            req_key
            for req_key in task.checks
            if by_key.get(req_key) != "passed"
            and not (
                resolved_outcome == "manual_pending"
                and by_key.get(req_key) == "manual_pending"
                and manual_keys is not None
                and req_key in manual_keys
            )
        ]
        if missing_or_failed:
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE,
                (
                    "run_checks cannot succeed without verified passed check results for: "
                    f"{', '.join(missing_or_failed)}"
                ),
                details={"missing_checks": cast("list[JsonValue]", missing_or_failed)},
            )

    for record in validated:
        if tree_changed and record.outcome == "passed":
            continue
        check_repo.add(record)


def _resolve_target_stage(
    *,
    stages: Sequence[AttemptStage],
    assignment_id: UUID,
    fencing_token: int,
    stage_id: str,
    stage_execution_id: UUID | None,
    round_no: int | None,
) -> AttemptStage:
    if stage_execution_id is not None:
        current_stage = next((s for s in stages if s.id == stage_execution_id), None)
        if current_stage is None:
            raise PreconditionFailed(
                ErrorCode.INVALID_TRANSITION,
                f"stage execution {stage_execution_id} not found for assignment {assignment_id}",
                details={"stage_execution_id": str(stage_execution_id)},
            )
        if current_stage.stage_id != stage_id or current_stage.fencing_token != fencing_token:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "stage_execution_id does not match stage_id or fencing_token",
                details={"stage_execution_id": str(stage_execution_id), "stage_id": stage_id},
            )
        if round_no is not None and current_stage.round_no != round_no:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                "stage_execution_id round_no mismatch",
                details={"expected_round": current_stage.round_no, "supplied_round": round_no},
            )
    elif round_no is not None:
        matching_round = [
            s
            for s in stages
            if s.stage_id == stage_id and s.round_no == round_no and s.fencing_token == fencing_token
        ]
        if not matching_round:
            raise PreconditionFailed(
                ErrorCode.INVALID_TRANSITION,
                f"no stage {stage_id!r} round {round_no} for assignment {assignment_id}",
                details={"stage_id": stage_id, "round_no": round_no},
            )
        if len(matching_round) != 1:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                "stage_execution_id is required when multiple executions exist for the same stage round",
                details={
                    "stage_id": stage_id,
                    "round_no": round_no,
                    "seqs": cast("list[JsonValue]", [s.seq for s in matching_round]),
                },
            )
        current_stage = matching_round[0]
    else:
        matching = [s for s in stages if s.stage_id == stage_id and s.fencing_token == fencing_token]
        if not matching:
            raise PreconditionFailed(
                ErrorCode.INVALID_TRANSITION,
                f"no running stage {stage_id!r} for assignment {assignment_id}",
                details={"stage_id": stage_id},
            )
        if len(matching) != 1:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                "stage_execution_id or round_no is required when multiple executions exist for a stage",
                details={
                    "stage_id": stage_id,
                    "rounds": cast("list[JsonValue]", [s.round_no for s in matching]),
                },
            )
        current_stage = matching[0]

    latest_round = max(
        (s.round_no for s in stages if s.stage_id == current_stage.stage_id),
        default=current_stage.round_no,
    )
    latest_seq = max(
        (s.seq for s in stages if s.stage_id == current_stage.stage_id),
        default=current_stage.seq,
    )
    if current_stage.round_no < latest_round or current_stage.seq < latest_seq:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            (
                f"late RecordStageResult rejected: round {current_stage.round_no} "
                f"(seq {current_stage.seq}) superseded by round {latest_round} (seq {latest_seq})"
            ),
            details={
                "stage_id": stage_id,
                "round_no": current_stage.round_no,
                "latest_round_no": latest_round,
                "seq": current_stage.seq,
                "latest_seq": latest_seq,
            },
        )
    if current_stage.state is not StageState.RUNNING:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            f"late RecordStageResult rejected: {stage_id!r} round {current_stage.round_no} already terminal",
            details={
                "stage_id": stage_id,
                "round_no": current_stage.round_no,
                "state": current_stage.state.value,
            },
        )
    return current_stage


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
    stage_execution_id: UUID | None = None,
    round_no: int | None = None,
    outcome_kind: str | None = None,
    ids: IdGenerator | None = None,
) -> AttemptStage:
    """Record a terminal stage result, rejecting stale fencing tokens and late/ambiguous round submissions."""
    if state is StageState.RUNNING:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "record_stage_result requires a terminal stage state",
            details={"field": "state", "state": state.value},
        )
    assignment, _lease, task, run = _verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    if task.status in TERMINAL_TASK_STATUSES:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "late RecordStageResult rejected: task is already terminal",
            details={"task_id": str(task.id), "status": task.status.value},
        )

    attempt_repo = uow.repo(AttemptRepository)
    stages = attempt_repo.list_stages(assignment.attempt_id)
    current_stage = _resolve_target_stage(
        stages=stages,
        assignment_id=assignment_id,
        fencing_token=fencing_token,
        stage_id=stage_id,
        stage_execution_id=stage_execution_id,
        round_no=round_no,
    )

    resolved_outcome = _derive_outcome_kind(
        stage_type=current_stage.stage_type,
        state=state,
        result_payload=result_payload,
        error_code=error_code,
        explicit_outcome_kind=outcome_kind,
    )
    _record_stage_checks(
        uow,
        stage=current_stage,
        task=task,
        state=state,
        resolved_outcome=resolved_outcome,
        result_payload=result_payload,
        now=now,
        ids=ids,
    )

    finished_stage = replace(
        current_stage,
        state=state,
        finished_at=now,
        result_payload=result_payload,
        error_code=error_code,
        outcome_kind=resolved_outcome,
    )
    attempt_repo.save_stage(finished_stage)

    attempt = attempt_repo.get(assignment.attempt_id)
    can_record_output = _is_valid_output_stage_result(
        stage_type=current_stage.stage_type,
        state=state,
        resolved_outcome=resolved_outcome,
    )
    effective_output_digest = output_digest if can_record_output else None
    if effective_output_digest is not None or (can_record_output and result_payload is not None):
        attempt_repo.save(
            replace(
                attempt,
                output_digest=effective_output_digest or attempt.output_digest,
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
        status=TaskStatus.READY if complete_assignment else task.status,
        output_digest=effective_output_digest or task.output_digest,
        review_rounds=task.review_rounds
        + (
            1
            if current_stage.stage_type == "agent_review"
            and resolved_outcome in {"verdict_green", "verdict_red", "verdict_attention"}
            else 0
        ),
        check_fix_rounds=task.check_fix_rounds
        + (1 if current_stage.stage_type == "run_checks" and state is StageState.FAILED else 0),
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


def _append_pending_manual_checks_wire(
    uow: UnitOfWork,
    *,
    task: RunTask,
    stages: Sequence[AttemptStage],
    checks_wire: list[dict[str, Any]],
    recorded_keys: set[str],
) -> None:
    latest_output_seq = max(
        (
            st.seq
            for st in stages
            if st.stage_type == "agent_step"
            and st.state is StageState.SUCCEEDED
            and st.outcome_kind == "success"
        ),
        default=0,
    )
    latest_checks_by_stage: dict[str, AttemptStage] = {}
    for st in stages:
        if st.stage_type == "run_checks" and (latest_output_seq == 0 or st.seq > latest_output_seq):
            latest_checks_by_stage[st.stage_id] = st
    manual_keys: frozenset[str] | None = None
    for st in latest_checks_by_stage.values():
        if (
            st.state is not StageState.SUCCEEDED
            or st.outcome_kind != "manual_pending"
            or st.result_payload is None
        ):
            continue
        raw_checks = st.result_payload.get("checks")
        if not isinstance(raw_checks, Sequence) or isinstance(raw_checks, (str, bytes)):
            continue
        if manual_keys is None:
            manual_keys = _frozen_manual_check_keys(uow, task)
        for raw_item in cast("Sequence[object]", raw_checks):
            if not isinstance(raw_item, Mapping):
                continue
            item = cast("Mapping[str, Any]", raw_item)
            chk_key = str(item.get("check_key", "")).strip()
            if (
                chk_key
                and chk_key in manual_keys
                and item.get("outcome") == "manual_pending"
                and chk_key not in recorded_keys
            ):
                raw_exec_id = item.get("check_execution_id")
                exec_uuid = (
                    str(raw_exec_id)
                    if raw_exec_id is not None
                    else str(uuid5(_CHECK_UUID_NS, f"{task.id}:{chk_key}"))
                )
                checks_wire.append(
                    {
                        "id": exec_uuid,
                        "check_key": chk_key,
                        "kind": "manual",
                        "required": chk_key in task.checks,
                        "state": "manual_pending",
                        "error_code": None,
                    }
                )
                recorded_keys.add(chk_key)


def _build_orch_task_state(
    uow: UnitOfWork,
    *,
    run_status: RunStatus,
    run_kind: str,
    task: RunTask,
    extra_state: Mapping[str, Any] = {},
) -> dict[str, Any]:
    forbidden_overrides = sorted(_AUTHORITATIVE_STATE_KEYS.intersection(extra_state.keys()))
    if forbidden_overrides:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"extra_state cannot override authoritative server fields: {', '.join(forbidden_overrides)}",
            details={"forbidden_keys": cast("list[JsonValue]", forbidden_overrides)},
        )

    open_reqs = [
        req for req in uow.repo(InboxRepository).list_open_for_run(task.run_id) if req.task_id == task.id
    ]
    attempt_repo = uow.repo(AttemptRepository)
    attempt: Attempt | None = None
    attempt_wire: dict[str, Any] | None = None
    stages: tuple[AttemptStage, ...] = ()
    history_wire: list[dict[str, Any]] = []
    if task.current_attempt_id is not None:
        attempt = attempt_repo.get(task.current_attempt_id)
        attempt_wire = {
            "id": str(attempt.id),
            "state": _ATTEMPT_STATE_TO_ORCH[attempt.state],
        }
        stages = attempt_repo.list_stages(attempt.id)
        for idx, stage in enumerate(stages, start=1):
            outcome_map: dict[str, Any] = {}
            if stage.result_payload is not None:
                thawed = thaw_json(stage.result_payload)
                if isinstance(thawed, dict):
                    outcome_map = cast("dict[str, Any]", thawed)
            if outcome_map.get("awaiting_answer") is True and not open_reqs and attempt.output_digest is None:
                continue
            history_wire.append(
                {
                    "record": {
                        "id": str(stage.id),
                        "seq": stage.seq or idx,
                        "stage_id": stage.stage_id,
                        "stage_type": stage.stage_type,
                        "round_no": stage.round_no,
                        "mode": stage.mode,
                        "state": _STAGE_STATE_TO_ORCH[stage.state],
                        "input_digest": "",
                        "outcome_kind": stage.outcome_kind,
                        "outcome": outcome_map,
                        "error_code": stage.error_code,
                        "runtime_started_at": stage.started_at.isoformat(),
                    },
                    "steps": [],
                }
            )

    check_records = uow.repo(CheckExecutionRepository).list_for_task(task.id)
    stale_check_ids = stale_check_ids_for_task(attempt_repo, task, check_records)
    latest_checks: dict[str, CheckExecution] = {
        chk.check_key: chk for chk in check_records if chk.id not in stale_check_ids
    }
    checks_wire = [
        {
            "id": str(chk.id),
            "check_key": chk.check_key,
            "kind": "command",
            "required": chk.check_key in task.checks,
            "state": chk.outcome,
            "error_code": None if chk.outcome == "passed" else "CHECK_FAILED",
        }
        for chk in latest_checks.values()
    ]
    recorded_keys = set(latest_checks)
    if attempt is not None:
        _append_pending_manual_checks_wire(
            uow,
            task=task,
            stages=stages,
            checks_wire=checks_wire,
            recorded_keys=recorded_keys,
        )

    review_records = uow.repo(ReviewRepository).list_for_task(task.id)
    attempt_reviews = (
        [] if attempt is None else [rev for rev in review_records if rev.attempt_id == attempt.id]
    )
    reviews_wire = (
        []
        if attempt is None
        else [
            {
                "id": str(rev.id),
                "output_id": str(attempt.id),
                "round_no": idx,
                "verdict": rev.verdict.value,
            }
            for idx, rev in enumerate(attempt_reviews, start=1)
        ]
    )

    has_valid_stage_output = (
        attempt is not None
        and attempt.output_digest is not None
        and any(
            _is_valid_output_stage_result(
                stage_type=st.stage_type,
                state=st.state,
                resolved_outcome=st.outcome_kind or "",
            )
            for st in stages
        )
    )
    has_attempt_review_proof = (
        attempt is not None and run_kind == RunKind.REVIEW_REQUEST.value and bool(attempt_reviews)
    )
    has_persisted_output = has_valid_stage_output or has_attempt_review_proof
    output_wire: dict[str, Any] | None = None
    if has_persisted_output and attempt is not None:
        output_wire = {
            "id": str(attempt.id),
            "source": "range" if run_kind == RunKind.REVIEW_REQUEST.value else "executor",
            "mounts": [],
            "changed_paths": [],
            "outside_write_scope": [],
        }

    open_requests_wire: list[dict[str, Any]] = [
        {
            "id": str(req.id),
            "task_id": str(req.task_id),
            "kind": "escalation",
            "audience": "owner",
            "state": req.status.value,
            "question_key": req.criterion_id,
            "payload": {"criterion_id": req.criterion_id} if req.criterion_id is not None else {},
            "created_at": req.created_at.isoformat(),
        }
        for req in open_reqs
    ]

    run_retries_used = sum(
        1
        for run_task in uow.repo(RunTaskRepository).list_for_run(task.run_id)
        for st in attempt_repo.list_stages_for_task(run_task.id)
        if st.mode == "retry"
    )
    gate_wire = {"required_checks": list(task.checks)} if task.kind in _GATE_TASK_KINDS else None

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
        "history": history_wire,
        "output": output_wire,
        "checks": checks_wire,
        "reviews": reviews_wire,
        "open_requests": open_requests_wire,
        "risk": None,
        "gate": gate_wire,
        "run_retries_used": run_retries_used,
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
    """Verify live assignment fencing and manifest ownership before delegating Phase-B finalization."""
    assignment, _lease, task, run = _verify_live_fencing(
        uow, assignment_id=assignment_id, fencing_token=fencing_token, now=now
    )
    if task.status in TERMINAL_TASK_STATUSES or task.current_attempt_id != assignment.attempt_id:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "cannot finalize context for inactive or superseded task attempt",
            details={"assignment_id": str(assignment_id), "task_id": str(task.id)},
        )
    stored = get_context_manifest(uow, submission.manifest_id)
    if (
        stored.workspace_id != assignment.workspace_id
        or stored.project_id != run.project_id
        or stored.run_id != assignment.run_id
        or stored.task_id != assignment.task_id
        or stored.attempt_id != assignment.attempt_id
    ):
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "context manifest does not belong to the fenced assignment",
            details={
                "assignment_id": str(assignment_id),
                "manifest_id": str(stored.id),
                "assignment_attempt_id": str(assignment.attempt_id),
                "manifest_attempt_id": None if stored.attempt_id is None else str(stored.attempt_id),
            },
        )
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
        raise ValidationFailed(ErrorCode.INVALID_REFERENCE, "task does not belong to run")

    expected_ver = task.row_version if expected_state_version is None else expected_state_version
    state = _build_orch_task_state(
        uow,
        run_status=run.status,
        run_kind=run.kind.value,
        task=task,
        extra_state=extra_state,
    )
    policy = dict(policy_overrides)
    if run.kind is RunKind.PLAN and "planner.policy" in bundle.config_snapshot:
        policy.update(thaw_json(bundle.config_snapshot["planner.policy"]))
        cap = bundle.config_snapshot["planner.review_caps"].get(task.display_key)
        if cap is not None:
            policy["review_max_rounds"] = min(cap, policy["review_max_rounds"])
    decision = decide_advance(
        state=state,
        workflow=thaw_json(bundle.workflow_definition),
        policy=policy,
        now=now.isoformat(),
        expected_state_version=expected_ver,
    )
    assign_repo = uow.repo(AssignmentRepository)
    active_assign = assign_repo.active_for_task(task_id)
    if decision.action == "run_stage":
        next_status = TaskStatus.EXECUTING if active_assign is not None else TaskStatus.READY
    elif decision.action == "wait_for":
        next_status = (
            TaskStatus.MANUAL_PENDING
            if decision.blocking_code == "WAITING_MANUAL_CHECK"
            else TaskStatus.AWAITING_DECISION
        )
    else:
        next_status = _ACTION_TO_STATUS.get(decision.action, task.status)

    next_attempt_id = None if decision.action in {"rework", "new_attempt"} else task.current_attempt_id
    next_output_digest = None if decision.action in {"rework", "new_attempt", "fail"} else task.output_digest
    next_check_fix_rounds = task.check_fix_rounds + (
        1 if decision.action == "rework" and decision.advance_rule == "E2" else 0
    )
    next_review_rounds = task.review_rounds + (
        1 if decision.action == "create_followups" and decision.advance_rule == "E2" else 0
    )
    updated_task = replace(
        task,
        status=next_status,
        current_attempt_id=next_attempt_id,
        output_digest=next_output_digest,
        check_fix_rounds=next_check_fix_rounds,
        review_rounds=next_review_rounds,
        last_activity_at=now,
        row_version=task.row_version + 1,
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
        attempt_id=task.current_attempt_id,
        resulting_state_version=updated_task.row_version,
    )
    uow.repo(DecisionRecordRepository).add(record)
    task_repo.save(updated_task, expected_version=task.row_version)

    if decision.action in {"accept", "done", "fail", "rework", "new_attempt", "create_followups"}:
        if active_assign is not None:
            assign_repo.save(
                replace(
                    active_assign,
                    state=AssignmentState.COMPLETED,
                    finished_at=now,
                    row_version=active_assign.row_version + 1,
                ),
                expected_version=active_assign.row_version,
            )
        if task.current_attempt_id is not None:
            attempt_repo = uow.repo(AttemptRepository)
            attempt = attempt_repo.get(task.current_attempt_id)
            if attempt.state is AttemptState.RUNNING:
                terminal_attempt_state = (
                    AttemptState.SUCCEEDED if decision.action in {"accept", "done"} else AttemptState.FAILED
                )
                attempt_repo.save(replace(attempt, state=terminal_attempt_state, finished_at=now))

    uow.record(
        TaskAdvanced(
            run_id=run_id,
            workspace_id=run.workspace_id,
            task_id=task_id,
            action=decision.action,
            advance_rule=decision.advance_rule,
        )
    )
    if next_status is TaskStatus.MANUAL_PENDING and task.status is not TaskStatus.MANUAL_PENDING:
        uow.record(
            DecisionRequested(
                run_id=run_id,
                workspace_id=run.workspace_id,
                task_id=task_id,
                request_id=_manual_check_request_uuid(task_id, decision),
            )
        )
    return decision, record, updated_task
