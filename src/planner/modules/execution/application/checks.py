"""Check execution identity, staleness tracking, parsing, and recording."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid5

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import EntityId
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.domain.models import (
    AttemptStage,
    CheckExecution,
    RunTask,
    StageState,
)
from planner.modules.execution.ports import (
    AttemptRepository,
    CheckExecutionRepository,
)


def manual_check_execution_id(stage_execution_id: UUID, check_key: str) -> UUID:
    """Return the deterministic ``CheckExecution.id`` for a check within a ``run_checks`` stage."""
    return uuid5(stage_execution_id, check_key)


def frozen_manual_check_keys(uow: UnitOfWork, task: RunTask) -> frozenset[str]:
    """Return task-bound check keys defined as ``kind='manual'`` in the frozen revision specification."""
    if task.revision_id is None or not task.checks:
        return frozenset()
    from planner.modules.execution.application import dispatch as _dispatch

    spec = _dispatch.get_revision_specification(uow, task.revision_id)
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
        if any(chk.id == manual_check_execution_id(st.id, chk.check_key) for st in fresh_check_stages):
            continue
        if any(
            chk.id == manual_check_execution_id(st.id, chk.check_key)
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
            manual_keys = frozen_manual_check_keys(uow, task)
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


def record_stage_checks(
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
            manual_keys = frozen_manual_check_keys(uow, task)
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
