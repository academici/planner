"""Stage start, context finalization, outcome validation, and result recording."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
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
)
from planner.modules.execution.domain.events import (
    StageResultRecorded,
    StageStarted,
)
from planner.modules.execution.domain.models import (
    TERMINAL_TASK_STATUSES,
    Assignment,
    AssignmentState,
    Attempt,
    AttemptStage,
    DecisionRecord,
    RunTask,
    StageState,
    TaskStatus,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    InboxRepository,
    RunTaskRepository,
)

from ._dispatch_constants import VALID_ORCH_OUTCOME_KINDS
from .checks import record_stage_checks
from .leasing import verify_live_fencing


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
    assignment, _lease, task, run = verify_live_fencing(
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
    if explicit not in VALID_ORCH_OUTCOME_KINDS:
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


def is_valid_output_stage_result(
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
    assignment, _lease, task, run = verify_live_fencing(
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
    record_stage_checks(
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
    can_record_output = is_valid_output_stage_result(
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


def finalize_stage_context(
    uow: UnitOfWork,
    *,
    assignment_id: UUID,
    fencing_token: int,
    submission: PhaseBSubmission,
    now: datetime,
) -> tuple[StoredContextManifest, VerifiedFinalizationResult]:
    """Verify live assignment fencing and manifest ownership before delegating Phase-B finalization."""
    assignment, _lease, task, run = verify_live_fencing(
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
