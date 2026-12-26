"""``orch_native.decide_advance`` state projection and task advancement."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid5

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import RunId, TaskId
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.domain.events import (
    DecisionRequested,
    TaskAdvanced,
)
from planner.modules.execution.domain.models import (
    AssignmentState,
    Attempt,
    AttemptStage,
    AttemptState,
    CheckExecution,
    DecisionRecord,
    RunKind,
    RunStatus,
    RunTask,
    StageState,
    TaskStatus,
    thaw_json,
)
from planner.modules.execution.domain.orch_bridge import AdvanceDecision
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    CheckExecutionRepository,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    InboxRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)

from ._dispatch_constants import (
    ACTION_TO_STATUS,
    ATTEMPT_STATE_TO_ORCH,
    AUTHORITATIVE_STATE_KEYS,
    CHECK_UUID_NS,
    GATE_TASK_KINDS,
    STAGE_STATE_TO_ORCH,
)
from .checks import frozen_manual_check_keys, stale_check_ids_for_task
from .stages import is_valid_output_stage_result


def _manual_check_request_uuid(task_id: TaskId, decision: AdvanceDecision) -> UUID:
    """Resolve the UUID identifier of a blocking manual check for DecisionRequested events."""
    for ref in decision.cause_refs:
        if ref.kind == "check":
            try:
                return UUID(ref.id)
            except ValueError:
                pass
    return uuid5(CHECK_UUID_NS, f"{task_id}:{decision.stage_id or 'manual'}")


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
            manual_keys = frozen_manual_check_keys(uow, task)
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
                    else str(uuid5(CHECK_UUID_NS, f"{task.id}:{chk_key}"))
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
    forbidden_overrides = sorted(AUTHORITATIVE_STATE_KEYS.intersection(extra_state.keys()))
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
            "state": ATTEMPT_STATE_TO_ORCH[attempt.state],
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
                        "state": STAGE_STATE_TO_ORCH[stage.state],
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
            is_valid_output_stage_result(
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
    gate_wire = {"required_checks": list(task.checks)} if task.kind in GATE_TASK_KINDS else None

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
    from . import dispatch as _dispatch

    decision = _dispatch.decide_advance(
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
        next_status = ACTION_TO_STATUS.get(decision.action, task.status)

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
