"""Run selection, blocking-reason, manual check, and attempt view builders."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast
from uuid import UUID

from planner.application_bus.context import AuthBasis
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Forbidden,
    NotFound,
)
from planner.kernel.ids import (
    AttemptId,
    RevisionId,
    ScopeId,
    TaskId,
)
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeRegistry
from planner.modules.access.public import (
    ROLE_RANK,
    MembershipRepository,
    Role,
)
from planner.modules.execution.public import (
    AssignmentRepository,
    AttemptRepository,
    AttemptStage,
    CheckExecution,
    CheckExecutionRepository,
    DecisionRecord,
    DecisionRecordRepository,
    DecisionRequest,
    ExecutionBundleRepository,
    ReviewRepository,
    Run,
    RunRepository,
    RunTask,
    RunTaskRepository,
    StageState,
    TaskStatus,
    manual_check_execution_id,
    stale_check_ids_for_task,
)
from planner.modules.planning.public import (
    CheckKind,
    CheckSpec,
    ManualDefinition,
    PlanRepository,
    RevisionRepository,
    get_revision_specification,
)

from ._shared import (
    run_wire_status,
)


def run_to_view(
    uow: UnitOfWork,
    run: Run,
    tasks: Sequence[RunTask],
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for task in tasks:
        key = task.status.value
        counts[key] = counts.get(key, 0) + 1
    plan_alias = ""
    revision_no: int | None = None
    if run.plan_id is not None:
        try:
            plan = uow.repo(PlanRepository).get(run.plan_id)
            plan_alias = plan.alias
        except NotFound:
            plan_alias = "PLAN"
    if run.revision_id is not None:
        try:
            revision_no = uow.repo(RevisionRepository).get_meta(run.revision_id).revision_no
        except NotFound:
            revision_no = None
    try:
        bundle = uow.repo(ExecutionBundleRepository).get(run.id)
        bundle_digest = bundle.spec_digest
        acceptance_scope = bundle.config_snapshot.get("planner.acceptance_scope")
    except NotFound:
        acceptance_scope = None
        bundle_digest = ""
    finished_at: str | None = (
        run.updated_at.isoformat() if run.status.value in {"completed", "failed", "cancelled"} else None
    )
    return {
        "run_id": str(run.id),
        "project_id": str(run.project_id),
        "revision_id": str(run.revision_id) if run.revision_id else None,
        "acceptance_scope": acceptance_scope,
        "selection": {"acceptance_scope": acceptance_scope, "task_keys": [task.display_key for task in tasks]}
        if acceptance_scope
        else None,
        "kind": run.kind.value,
        "plan_id": None if run.plan_id is None else str(run.plan_id),
        "plan_alias": plan_alias,
        "revision_no": revision_no,
        "status": run_wire_status(run.status),
        "stop_code": None,
        "unmetered": False,
        "health": {"status": "healthy" if not run.emergency_stopped else "stopped"},
        "counts_by_status": counts,
        "started_at": run.created_at.isoformat(),
        "finished_at": finished_at,
        "review_grouping": "by_task",
        "bundle_digest": bundle_digest,
        "work_policy_default": {},
        "budget_ceiling": None,
        "row_version": run.row_version,
        "emergency_stopped": run.emergency_stopped,
    }


def _latest_failed_stage(stages: Sequence[AttemptStage]) -> AttemptStage | None:
    for st in reversed(stages):
        if st.state in {StageState.FAILED, StageState.TIMED_OUT, StageState.CANCELLED}:
            return st
    return None


def _blocking_reason_for_awaiting(
    task: RunTask,
    task_open_requests: Sequence[DecisionRequest],
    stages: Sequence[AttemptStage],
    decisions: Sequence[DecisionRecord],
    checks: Sequence[CheckExecution],
) -> dict[str, Any]:
    if task_open_requests:
        return {
            "code": "WAITING_ANSWER",
            "message": "Ожидается ответ на запрос во входящих.",
            "resolver_role": "owner",
            "open_request_ids": [str(r.id) for r in task_open_requests],
        }
    latest_dec = decisions[-1] if decisions else None
    current_stages = (
        [s for s in stages if s.attempt_id == task.current_attempt_id]
        if task.current_attempt_id is not None
        else list(stages)
    )
    failed_stage = _latest_failed_stage(current_stages)
    failed_checks = [c.check_key for c in checks if c.outcome in {"failed", "error"}]

    if latest_dec is not None and latest_dec.action == "create_followups":
        target = task.display_key.removesuffix("#gate")
        detail = f" ({', '.join(failed_checks)})" if failed_checks else ""
        payload: dict[str, Any] = {
            "code": "FOLLOWUP_REQUIRED",
            "message": (
                f"Проверка{detail} не пройдена на {task.display_key}. "
                f"Требуется доработка (адресат: owner / {target})."
            ),
            "resolver_role": "owner",
            "action": "create_followups",
            "target": target,
            "reason_codes": list(latest_dec.reason_codes),
        }
        if failed_stage is not None:
            payload["stage_id"] = failed_stage.stage_id
            payload["stage_type"] = failed_stage.stage_type
        if failed_checks:
            payload["check_keys"] = failed_checks
        return payload

    reason_codes = list(latest_dec.reason_codes) if latest_dec is not None else []
    error_code = (
        failed_stage.error_code
        if failed_stage is not None and failed_stage.error_code
        else (reason_codes[0] if reason_codes else (latest_dec.blocking_code if latest_dec else None))
    )
    code = error_code or "ACTION_REQUIRED"
    if failed_stage is not None:
        err_text = failed_stage.error_code or failed_stage.outcome_kind or failed_stage.state.value
        message = (
            f"Стадия {failed_stage.stage_id} завершилась с ошибкой ({err_text}). "
            "Требуется действие владельца."
        )
    elif latest_dec is not None and latest_dec.blocking_code:
        detail = ", ".join(reason_codes) if reason_codes else latest_dec.blocking_code
        message = f"Задача остановлена ({detail}). Требуется действие владельца."
    else:
        message = "Задача остановлена и требует действия владельца."
    escalated: dict[str, Any] = {
        "code": code,
        "message": message,
        "resolver_role": "owner",
        "action": "owner_intervention",
    }
    if reason_codes:
        escalated["reason_codes"] = reason_codes
    if failed_stage is not None:
        escalated["stage_id"] = failed_stage.stage_id
        escalated["stage_type"] = failed_stage.stage_type
        escalated["error_code"] = (
            failed_stage.error_code or failed_stage.outcome_kind or failed_stage.state.value
        )
    elif error_code is not None:
        escalated["error_code"] = error_code
    if failed_checks:
        escalated["check_keys"] = failed_checks
    return escalated


def _blocking_reason_for_blocked(
    task: RunTask,
    stages: Sequence[AttemptStage],
) -> dict[str, Any] | None:
    if task.current_attempt_id is None:
        return None
    current_stages = [s for s in stages if s.attempt_id == task.current_attempt_id]
    failed_stage = _latest_failed_stage(current_stages)
    if task.required_host_id is None and failed_stage is None:
        return None
    recovery: dict[str, Any] = {
        "code": "RECOVERY_REQUIRED",
        "message": "Проверьте рабочую копию и последнюю попытку. Автоповтор остановлен.",
        "resolver_role": "owner",
        "action": "inspect_and_recover",
    }
    if failed_stage is not None:
        err_text = failed_stage.error_code or failed_stage.outcome_kind or failed_stage.state.value
        recovery["stage_id"] = failed_stage.stage_id
        recovery["stage_type"] = failed_stage.stage_type
        recovery["error_code"] = err_text
        recovery["message"] = (
            f"Стадия {failed_stage.stage_id} завершилась с ошибкой ({err_text}). "
            "Проверьте рабочую копию и последнюю попытку. Автоповтор остановлен."
        )
    return recovery


def _blocking_reason_for_manual_pending(
    task: RunTask,
    stages: Sequence[AttemptStage],
) -> dict[str, Any]:
    current_stages = (
        [s for s in stages if s.attempt_id == task.current_attempt_id]
        if task.current_attempt_id is not None
        else list(stages)
    )
    latest_checks_stage = next(
        (s for s in reversed(current_stages) if s.stage_type == "run_checks"),
        None,
    )
    if latest_checks_stage is not None and latest_checks_stage.state in {
        StageState.FAILED,
        StageState.TIMED_OUT,
        StageState.CANCELLED,
    }:
        err_text = (
            latest_checks_stage.error_code
            or latest_checks_stage.outcome_kind
            or latest_checks_stage.state.value
        )
        return {
            "code": err_text,
            "message": (
                f"Стадия {latest_checks_stage.stage_id} завершилась с ошибкой ({err_text}). "
                "Требуется действие владельца."
            ),
            "resolver_role": "owner",
            "action": "owner_intervention",
            "stage_id": latest_checks_stage.stage_id,
            "stage_type": latest_checks_stage.stage_type,
            "error_code": err_text,
        }
    return {
        "code": "WAITING_MANUAL_CHECK",
        "message": "Ожидается результат ручной проверки.",
        "resolver_role": "owner",
    }


def _blocking_reason_for_rework(
    task: RunTask,
    decisions: Sequence[DecisionRecord],
    checks: Sequence[CheckExecution],
) -> dict[str, Any] | None:
    failed_checks = [c.check_key for c in checks if c.outcome in {"failed", "error"}]
    latest_dec = decisions[-1] if decisions else None
    if not failed_checks and (latest_dec is None or latest_dec.action != "rework"):
        return None
    detail = f" ({', '.join(failed_checks)})" if failed_checks else ""
    rework: dict[str, Any] = {
        "code": "REWORK_REQUIRED",
        "message": f"Требуется доработка задачи {task.display_key}{detail}.",
        "resolver_role": "executor",
        "action": "rework",
        "target": task.display_key,
    }
    if failed_checks:
        rework["check_keys"] = failed_checks
    if latest_dec is not None and latest_dec.reason_codes:
        rework["reason_codes"] = list(latest_dec.reason_codes)
    return rework


def _blocking_reason_for_failed(
    task: RunTask,
    stages: Sequence[AttemptStage],
    decisions: Sequence[DecisionRecord],
    checks: Sequence[CheckExecution],
) -> dict[str, Any] | None:
    latest_dec = decisions[-1] if decisions else None
    current_stages = (
        [s for s in stages if s.attempt_id == task.current_attempt_id]
        if task.current_attempt_id is not None
        else list(stages)
    )
    failed_stage = _latest_failed_stage(current_stages)
    failed_checks = [c.check_key for c in checks if c.outcome in {"failed", "error"}]
    if not failed_checks and failed_stage is None and latest_dec is None:
        return None
    reason_codes = list(latest_dec.reason_codes) if latest_dec is not None else []
    err_code = (
        failed_stage.error_code
        if failed_stage is not None and failed_stage.error_code
        else (reason_codes[0] if reason_codes else "TASK_FAILED")
    )
    failed_payload: dict[str, Any] = {
        "code": err_code,
        "message": f"Задача {task.display_key} завершилась отказом ({err_code}).",
        "resolver_role": "owner",
        "action": "review_failure",
    }
    if failed_stage is not None:
        failed_payload["stage_id"] = failed_stage.stage_id
        failed_payload["stage_type"] = failed_stage.stage_type
    if failed_checks:
        failed_payload["check_keys"] = failed_checks
    if reason_codes:
        failed_payload["reason_codes"] = reason_codes
    return failed_payload


def _task_blocking_reason(
    task: RunTask,
    open_requests: Sequence[DecisionRequest],
    *,
    stages: Sequence[AttemptStage] = (),
    decisions: Sequence[DecisionRecord] = (),
    checks: Sequence[CheckExecution] = (),
) -> dict[str, Any] | None:
    if task.status is TaskStatus.BLOCKED:
        return _blocking_reason_for_blocked(task, stages)
    if task.status is TaskStatus.AWAITING_DECISION:
        task_open = [r for r in open_requests if r.task_id == task.id]
        return _blocking_reason_for_awaiting(task, task_open, stages, decisions, checks)
    if task.status is TaskStatus.MANUAL_PENDING:
        return _blocking_reason_for_manual_pending(task, stages)
    if task.status is TaskStatus.REWORK_REQUIRED:
        return _blocking_reason_for_rework(task, decisions, checks)
    if task.status is TaskStatus.FAILED:
        return _blocking_reason_for_failed(task, stages, decisions, checks)
    return None


def task_to_view(
    uow: UnitOfWork,
    task: RunTask,
    *,
    open_requests: Sequence[DecisionRequest] = (),
    prerequisites: Sequence[str] | None = None,
) -> dict[str, Any]:
    if prerequisites is None:
        prerequisites = [
            str(e.prerequisite_task_id)
            for e in uow.repo(RunTaskRepository).edges_for_run(task.run_id)
            if e.dependent_task_id == task.id
        ]
    attempt_repo = uow.repo(AttemptRepository)
    stages = attempt_repo.list_stages_for_task(task.id)
    attempt_ids: list[UUID] = []
    seen_attempts: set[UUID] = set()
    if task.current_attempt_id is not None:
        attempt_ids.append(task.current_attempt_id)
        seen_attempts.add(task.current_attempt_id)
    for st in stages:
        if st.attempt_id not in seen_attempts:
            seen_attempts.add(st.attempt_id)
            attempt_ids.append(st.attempt_id)
    attempts_summary: list[dict[str, Any]] = []
    for aid in attempt_ids:
        try:
            att = attempt_repo.get(AttemptId(aid))
            attempts_summary.append(
                {
                    "attempt_id": str(att.id),
                    "attempt_no": att.attempt_no,
                    "state": att.state.value,
                    "started_at": att.started_at.isoformat(),
                    "finished_at": None if att.finished_at is None else att.finished_at.isoformat(),
                }
            )
        except NotFound:
            pass
    attempts_summary.sort(key=lambda a: int(a["attempt_no"]))
    decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
    raw_checks = uow.repo(CheckExecutionRepository).list_for_task(task.id)
    if task.current_attempt_id is not None:
        stale_ids = stale_check_ids_for_task(attempt_repo, task, raw_checks)
        latest_checks = tuple({c.check_key: c for c in raw_checks if c.id not in stale_ids}.values())
    else:
        latest_checks = tuple({c.check_key: c for c in raw_checks}.values())
    return {
        "task_id": str(task.id),
        "display_key": task.display_key,
        "kind": task.kind.value,
        "status": task.status.value,
        "blocking_reason": _task_blocking_reason(
            task,
            open_requests,
            stages=stages,
            decisions=decisions,
            checks=latest_checks,
        ),
        "output_digest": task.output_digest,
        "required_host_id": str(task.required_host_id) if task.required_host_id else None,
        "review_mode": task.review_mode,
        "review_profile": task.review_profile,
        "work_policy": None,
        "attempts": attempts_summary,
        "accepted_output_id": str(task.current_attempt_id)
        if task.status is TaskStatus.ACCEPTED and task.current_attempt_id is not None
        else None,
        "check_fix_rounds": task.check_fix_rounds,
        "review_rounds": task.review_rounds,
        "row_version": task.row_version,
        "depends_on": list(prerequisites),
    }


def revision_check_specs(uow: UnitOfWork, revision_id: RevisionId | None) -> dict[str, dict[str, Any]]:
    if revision_id is None:
        return {}
    try:
        doc = uow.repo(RevisionRepository).get_document(revision_id)
    except NotFound:
        return {}
    raw_checks = doc.get("checks")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_checks, list):
        for entry in raw_checks:
            if not isinstance(entry, Mapping):
                continue
            key = str(entry.get("key", "")).strip()
            owner = str(entry.get("owner", "")).strip()
            if not key:
                continue
            full = f"{owner}:{key}" if owner else key
            info = dict(entry)
            out[full] = info
            out.setdefault(key, info)
    return out


def frozen_manual_check_specs(uow: UnitOfWork, task: RunTask) -> dict[str, CheckSpec]:
    """Return task-bound manual ``CheckSpec`` definitions from the frozen revision specification."""
    if task.revision_id is None or not task.checks:
        return {}
    try:
        spec = get_revision_specification(uow, task.revision_id)
    except NotFound:
        return {}
    task_check_set = set(task.checks)
    out: dict[str, CheckSpec] = {}
    for chk in spec.checks:
        if chk.kind is not CheckKind.MANUAL:
            continue
        full_key = f"{chk.owner}:{chk.key}" if chk.owner else chk.key
        if full_key in task_check_set:
            out[full_key] = chk
        elif chk.owner == task.display_key and chk.key in task_check_set:
            out[chk.key] = chk
    return out


def find_pending_manual_check(
    uow: UnitOfWork,
    check_exec_id: UUID,
) -> tuple[RunTask, str, CheckSpec]:
    candidate_tasks = list(uow.repo(RunTaskRepository).list_by_status(TaskStatus.MANUAL_PENDING, limit=500))

    attempt_repo = uow.repo(AttemptRepository)
    check_repo = uow.repo(CheckExecutionRepository)
    for t in candidate_tasks:
        if t.status is not TaskStatus.MANUAL_PENDING:
            continue
        manual_specs = frozen_manual_check_specs(uow, t)
        if not manual_specs:
            continue
        task_checks = check_repo.list_for_task(t.id)
        stale_ids = stale_check_ids_for_task(attempt_repo, t, task_checks)
        recorded_keys = {c.check_key for c in task_checks if c.id not in stale_ids}
        candidate_keys, payload_by_key = _extract_task_pending_manual_checks(
            uow,
            task=t,
            recorded_keys=recorded_keys,
            manual_specs=manual_specs,
        )
        for ck in candidate_keys:
            item_meta = payload_by_key.get(ck, {})
            raw_id = item_meta.get("check_execution_id")
            if raw_id is None:
                continue
            try:
                resolved_id = UUID(str(raw_id))
            except ValueError:
                continue
            if resolved_id == check_exec_id:
                return t, ck, manual_specs[ck]
    raise NotFound(
        ErrorCode.NOT_FOUND,
        f"Pending manual check {check_exec_id} not found",
        details={"check_execution_id": str(check_exec_id)},
    )


def require_resolver_role(
    uow: UnitOfWork,
    basis: AuthBasis,
    *,
    run: Run,
    required_role_name: str,
    check_key: str,
) -> None:
    try:
        required_role = Role(required_role_name)
    except ValueError:
        required_role = Role.OWNER
    scopes = uow.repo(ScopeRegistry)
    chain_ids = [rec.id for rec in scopes.ancestors(ScopeId(run.project_id))]
    for extra_id in (ScopeId(run.id), *((ScopeId(run.plan_id),) if run.plan_id is not None else ())):
        if extra_id not in chain_ids:
            chain_ids.append(extra_id)
    memberships = uow.repo(MembershipRepository).for_principal(basis.actor.principal_id, chain_ids)
    highest_rank = max((ROLE_RANK.get(m.role, -1) for m in memberships), default=-1)
    if highest_rank < ROLE_RANK[required_role]:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            f"Manual check {check_key!r} requires role {required_role.value!r} or higher",
            details={"required_role": required_role.value, "check_key": check_key},
        )


def _extract_task_pending_manual_checks(
    uow: UnitOfWork,
    *,
    task: RunTask,
    recorded_keys: set[str],
    manual_specs: Mapping[str, CheckSpec],
) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    if task.current_attempt_id is None:
        return [], {}
    stages = uow.repo(AttemptRepository).list_stages(task.current_attempt_id)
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
    candidate_keys: list[str] = []
    payload_by_key: dict[str, Mapping[str, Any]] = {}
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
        for raw_item in cast("Sequence[object]", raw_checks):
            if not isinstance(raw_item, Mapping):
                continue
            item = cast("Mapping[str, Any]", raw_item)
            if item.get("outcome") != "manual_pending":
                continue
            ck = str(item.get("check_key", "")).strip()
            if ck and ck in manual_specs and ck not in recorded_keys:
                raw_id = item.get("check_execution_id")
                try:
                    resolved_id = (
                        UUID(str(raw_id)) if raw_id is not None else manual_check_execution_id(st.id, ck)
                    )
                except ValueError:
                    resolved_id = manual_check_execution_id(st.id, ck)
                payload_by_key[ck] = {**item, "check_execution_id": str(resolved_id)}
                if ck not in candidate_keys:
                    candidate_keys.append(ck)
    return candidate_keys, payload_by_key


def pending_manual_checks_for_run(
    uow: UnitOfWork,
    *,
    run: Run,
    tasks: Sequence[RunTask],
    rev_checks: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    del rev_checks
    items: list[dict[str, Any]] = []
    attempt_repo = uow.repo(AttemptRepository)
    check_repo = uow.repo(CheckExecutionRepository)
    recorded_by_task: dict[TaskId, set[str]] = {}
    for t in tasks:
        task_checks = check_repo.list_for_task(t.id)
        stale_ids = stale_check_ids_for_task(attempt_repo, t, task_checks)
        recorded_by_task[t.id] = {c.check_key for c in task_checks if c.id not in stale_ids}
    for task in tasks:
        if task.status is not TaskStatus.MANUAL_PENDING:
            continue
        recorded = recorded_by_task.get(task.id, set())
        manual_specs = frozen_manual_check_specs(uow, task)
        if not manual_specs:
            continue
        candidate_keys, payload_by_key = _extract_task_pending_manual_checks(
            uow,
            task=task,
            recorded_keys=recorded,
            manual_specs=manual_specs,
        )
        for ck in candidate_keys:
            spec = manual_specs[ck]
            manual_def = spec.definition if isinstance(spec.definition, ManualDefinition) else None
            item_meta = payload_by_key.get(ck, {})
            raw_exec_id = item_meta.get("check_execution_id")
            if raw_exec_id is None:
                continue
            try:
                exec_id = UUID(str(raw_exec_id))
            except ValueError:
                continue
            actor_role = manual_def.actor_role if manual_def is not None else "owner"
            instructions = (
                manual_def.instructions_md
                if manual_def is not None and manual_def.instructions_md
                else str(spec.title or "")
            )
            display_check = ck if ":" in ck else f"{task.display_key}:{ck}"
            items.append(
                {
                    "kind": "manual_check",
                    "state": "open",
                    "request_id": str(exec_id),
                    "revision": task.row_version,
                    "run_id": str(run.id),
                    "plan_id": None if run.plan_id is None else str(run.plan_id),
                    "task_id": str(task.id),
                    "task_display_key": task.display_key,
                    "resolver_role": actor_role,
                    "audience": actor_role,
                    "deadline_at": None,
                    "payload": {
                        "check_execution_id": str(exec_id),
                        "check_key": display_check,
                        "summary": str(spec.title or display_check),
                        "actor_role": actor_role,
                        "instructions": instructions,
                    },
                }
            )
    return items


def decision_request_wire(
    req: DecisionRequest,
    *,
    run: Run,
    task: RunTask | None,
) -> dict[str, Any]:
    return {
        "kind": "question",
        "state": req.status.value,
        "request_id": str(req.id),
        "revision": req.row_version,
        "run_id": str(req.run_id),
        "plan_id": None if run.plan_id is None else str(run.plan_id),
        "task_id": str(req.task_id),
        "task_display_key": None if task is None else task.display_key,
        "resolver_role": "owner",
        "audience": "owner",
        "deadline_at": None,
        "created_at": req.created_at.isoformat(),
        "answered_at": None if req.answered_at is None else req.answered_at.isoformat(),
        "payload": {
            "question": req.prompt,
            "options": list(req.options),
        },
    }


def read_attempt_and_stages(
    uow: UnitOfWork,
    attempt_id: AttemptId,
) -> tuple[RunTask, Run, dict[str, Any]]:
    attempt_repo = uow.repo(AttemptRepository)
    attempt = attempt_repo.get(attempt_id)
    run = uow.repo(RunRepository).get(attempt.run_id)
    task = uow.repo(RunTaskRepository).get(attempt.task_id)
    assignment = uow.repo(AssignmentRepository).active_for_task(task.id)
    stages = attempt_repo.list_stages(attempt_id)
    checks = uow.repo(CheckExecutionRepository).list_for_task(task.id)
    reviews = [r for r in uow.repo(ReviewRepository).list_for_task(task.id) if r.attempt_id == attempt.id]
    outputs: list[Any] = []
    if attempt.output_payload:
        raw_out = attempt.output_payload.get("sealed_outputs")
        if isinstance(raw_out, list):
            outputs = list(cast("list[Any]", raw_out))
    payload: dict[str, Any] = {
        "attempt_id": str(attempt.id),
        "attempt_no": attempt.attempt_no,
        "state": attempt.state.value,
        "worker_id": None if assignment is None else str(assignment.worker_id),
        "host_id": None if assignment is None else str(assignment.host_id),
        "started_at": attempt.started_at.isoformat(),
        "finished_at": None if attempt.finished_at is None else attempt.finished_at.isoformat(),
        "end_reason": None,
        "stages": [
            {
                "stage_record_id": str(s.id),
                "stage_id": s.stage_id,
                "stage_type": s.stage_type,
                "round_no": s.round_no,
                "seq": s.seq,
                "mode": s.mode,
                "state": s.state.value,
                "outcome_kind": s.outcome_kind,
                "error_code": s.error_code,
                "started_at": s.started_at.isoformat(),
                "finished_at": None if s.finished_at is None else s.finished_at.isoformat(),
            }
            for s in stages
        ],
        "steps": [],
        "outputs": outputs,
        "checks": [
            {
                "check_execution_id": str(c.id),
                "check_key": c.check_key,
                "check_spec_id": None if c.check_spec_id is None else str(c.check_spec_id),
                "state": c.outcome,
                "outcome": c.outcome,
                "recorded_at": c.recorded_at.isoformat(),
            }
            for c in checks
        ],
        "reviews": [
            {
                "review_id": str(r.id),
                "round_no": idx,
                "profile_key": r.profile,
                "profile": r.profile,
                "verdict": r.verdict.value,
                "open_blockers": r.open_blockers,
                "residual_risk": "none",
                "evidence_refs": [],
                "recorded_at": r.recorded_at.isoformat(),
            }
            for idx, r in enumerate(reviews, start=1)
        ],
        "findings": [],
        "effects": [],
        "recoveries": [],
    }
    return task, run, payload
