"""Governance application commands: PlanAcceptance, carry-forward, budgets, inbox, reviews."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, NotFound, PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import PrincipalId, RunId, TaskId
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.application.dispatch import stale_check_ids_for_task
from planner.modules.execution.domain.events import (
    DecisionAnswered,
    DecisionRequested,
    PlanAccepted,
    ResultCarriedForward,
)
from planner.modules.execution.domain.governance import (
    BudgetAccount,
    BudgetReservation,
    CarryForwardRecord,
    DecisionAnswer,
    DecisionRequest,
    DecisionRequestStatus,
    PlanAcceptanceEvaluation,
    PlanAcceptanceRecord,
    ReviewRecord,
    ReviewVerdict,
    check_budget_available,
    evaluate_plan_acceptance,
    validate_carry_forward,
    verify_review_tree_freshness,
)
from planner.modules.execution.domain.models import (
    TERMINAL_TASK_STATUSES,
    CheckExecution,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    StageState,
    TaskStatus,
)
from planner.modules.execution.ports import (
    AttemptRepository,
    BudgetRepository,
    CarryForwardRepository,
    CheckExecutionRepository,
    ExecutionBundleRepository,
    InboxRepository,
    PlanAcceptanceRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.planning.public import get_revision_specification

__all__ = [
    "answer_decision_request",
    "carry_forward_task_result",
    "complete_run_if_terminal",
    "consume_budget",
    "open_decision_request",
    "record_review_verdict",
    "reserve_budget",
    "run_plan_acceptance",
]


def _resolve_task_check_proofs(
    uow: UnitOfWork,
    task: RunTask,
) -> tuple[CheckExecution, ...]:
    """Return check executions recorded on ``task`` (or its verified carry-forward ancestor)."""
    check_repo = uow.repo(CheckExecutionRepository)
    attempt_repo = uow.repo(AttemptRepository)
    task_repo = uow.repo(RunTaskRepository)
    visited: set[TaskId] = set()
    current = task
    collected: list[CheckExecution] = []
    while current.id not in visited:
        visited.add(current.id)
        rows = check_repo.list_for_task(current.id)
        if rows:
            stale_ids = stale_check_ids_for_task(attempt_repo, current, rows)
            fresh = [chk for chk in rows if chk.id not in stale_ids]
            if fresh:
                collected[0:0] = fresh
        if current.carried_forward_from_task_id is None:
            break
        current = task_repo.get(current.carried_forward_from_task_id)
    return tuple(collected)


def _resolve_task_reviews(
    uow: UnitOfWork,
    task: RunTask,
) -> tuple[ReviewRecord, ...]:
    review_repo = uow.repo(ReviewRepository)
    task_repo = uow.repo(RunTaskRepository)
    visited: set[TaskId] = set()
    current = task
    collected: list[ReviewRecord] = []
    while current.id not in visited:
        visited.add(current.id)
        rows = review_repo.list_for_task(current.id)
        if rows:
            collected[0:0] = rows
        if current.carried_forward_from_task_id is None:
            break
        current = task_repo.get(current.carried_forward_from_task_id)
    return tuple(collected)


def _collect_gate_satisfied_criteria(
    uow: UnitOfWork, tasks: Sequence[RunTask], spec_document: Mapping[str, Any]
) -> set[str]:
    """Gate statements only attest to that gate's criteria. Manual criteria need a decision."""
    obligations = {
        doc["task_key"]: {
            str(c["target"]): str(c["kind"])
            for c in doc.get("completion_conditions", ())
            if c.get("required") and str(c.get("condition_id", "")).startswith("criterion:")
        }
        for doc in spec_document["tasks"]
    }
    attempt_repo = uow.repo(AttemptRepository)
    found: set[str] = set()
    for task in tasks:
        if task.status is not TaskStatus.ACCEPTED or task.current_attempt_id is None:
            continue
        owned = obligations.get(task.display_key, {})
        if task.kind.value in {"item", "unit"}:
            # There is no separate gate stage here. Acceptance also validates every check
            # and the most recent review against this attempt and candidate.
            for key, kind in owned.items():
                if (kind == "checks_passed" and task.checks) or (
                    kind == "review_approved" and task.review_mode == "required"
                ):
                    found.add(key)
            continue
        for stage in attempt_repo.list_stages(task.current_attempt_id):
            if (
                stage.state is not StageState.SUCCEEDED
                or stage.outcome_kind != "accepted"
                or stage.result_payload is None
                or stage.result_payload.get("accepted") is not True
            ):
                continue
            if stage.stage_type not in {"acceptance_gate", "phase_gate", "plan_acceptance"}:
                continue
            raw_criteria = stage.result_payload.get("satisfied_criteria")
            basis = stage.result_payload.get("basis")
            if isinstance(basis, Mapping):
                raw_criteria = cast("Mapping[str, Any]", basis).get("satisfied_criteria", raw_criteria)
            if isinstance(raw_criteria, Sequence) and not isinstance(raw_criteria, (str, bytes)):
                for crit in cast("Sequence[Any]", raw_criteria):
                    val = str(crit).strip()
                    if owned.get(val) == "checks_passed" or (
                        owned.get(val) == "review_approved" and task.review_mode == "required"
                    ):
                        found.add(val)
    return found


def _collect_decision_satisfied_criteria(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    workspace_id: UUID,
    criterion_decision_ids: Mapping[str, UUID],
) -> set[str]:
    if not criterion_decision_ids:
        return set()
    inbox = uow.repo(InboxRepository)
    approved_options = {"accept", "approve", "accept_deviation", "satisfied"}
    verified: set[str] = set()
    for raw_crit, request_id in criterion_decision_ids.items():
        crit = raw_crit.strip()
        if not crit:
            continue
        try:
            req = inbox.get_request(request_id)
        except NotFound:
            continue
        if (
            req.run_id != run_id
            or req.workspace_id != workspace_id
            or req.status is not DecisionRequestStatus.ANSWERED
            or req.criterion_id is None
            or req.criterion_id != crit
        ):
            continue
        answer = inbox.get_answer_for_request(request_id)
        if answer is not None and answer.chosen_option.strip().lower() in approved_options:
            verified.add(crit)
    return verified


def _normalize_criterion_check_ref(ref: str, owner: str) -> tuple[str, ...]:
    cleaned = ref.strip()
    if not cleaned:
        return ()
    if ":" in cleaned:
        return (cleaned,)
    candidates = [f"{owner}:{cleaned}"]
    if "/" in owner:
        candidates.append(f"{owner.split('/', 1)[0]}:{cleaned}")
    return tuple(candidates)


def _owner_matches_task(owner: str, task: RunTask) -> bool:
    return (
        task.display_key == owner
        or task.display_key == f"{owner}#gate"
        or task.display_key.startswith(f"{owner}/")
    )


def _index_latest_check_proofs(
    run: Run,
    tasks: Sequence[RunTask],
    checks_by_task: Mapping[TaskId, Sequence[CheckExecution]],
    spec_checks_by_id: Mapping[Any, Any],
    spec_checks_by_full_key: Mapping[str, Any],
) -> dict[Any, tuple[CheckExecution, RunTask]]:
    latest_by_check_id: dict[Any, tuple[CheckExecution, RunTask]] = {}
    for task in tasks:
        if task.status is not TaskStatus.ACCEPTED:
            continue
        for chk in checks_by_task.get(task.id, ()):
            if chk.workspace_id != run.workspace_id:
                continue
            if chk.check_spec_id is not None:
                spec_chk = spec_checks_by_id.get(chk.check_spec_id)
                if spec_chk is None:
                    continue
                full_key = f"{spec_chk.owner}:{spec_chk.key}"
                if chk.check_key not in {full_key, spec_chk.key}:
                    continue
            else:
                spec_chk = spec_checks_by_full_key.get(chk.check_key)
                if spec_chk is None or spec_chk.kind.value == "manual":
                    continue
            if not _owner_matches_task(spec_chk.owner, task):
                continue
            if task.carried_forward_from_task_id is None and (
                chk.revision_id != run.revision_id or chk.run_id != run.id
            ):
                continue
            prev = latest_by_check_id.get(spec_chk.id)
            if prev is None or (chk.recorded_at, str(chk.id)) >= (prev[0].recorded_at, str(prev[0].id)):
                latest_by_check_id[spec_chk.id] = (chk, task)
    return latest_by_check_id


def _is_manual_criterion_satisfied(
    crit: Any,
    spec_checks_by_full_key: Mapping[str, Any],
    latest_by_check_id: Mapping[Any, tuple[CheckExecution, RunTask]],
) -> bool:
    has_manual_check = False
    for raw_ref in crit.checks:
        matched_spec = next(
            (
                spec_checks_by_full_key[cand]
                for cand in _normalize_criterion_check_ref(raw_ref, crit.owner)
                if cand in spec_checks_by_full_key
            ),
            None,
        )
        if matched_spec is None:
            return False
        if matched_spec.kind.value == "manual":
            has_manual_check = True
        entry = latest_by_check_id.get(matched_spec.id)
        if entry is None:
            return False
        proof, owner_task = entry
        if proof.outcome != "passed" or not _owner_matches_task(crit.owner, owner_task):
            return False
    return has_manual_check


def _collect_manual_check_satisfied_criteria(
    uow: UnitOfWork,
    *,
    run: Run,
    tasks: Sequence[RunTask],
    checks_by_task: Mapping[TaskId, Sequence[CheckExecution]],
) -> set[str]:
    """Satisfy manual criteria strictly from fresh passed manual check proofs bound to the revision."""
    if run.revision_id is None:
        return set()
    try:
        spec = get_revision_specification(uow, run.revision_id)
    except NotFound:
        return set()

    spec_checks_by_id = {chk.id: chk for chk in spec.checks}
    spec_checks_by_full_key = {f"{chk.owner}:{chk.key}": chk for chk in spec.checks}
    latest_by_check_id = _index_latest_check_proofs(
        run, tasks, checks_by_task, spec_checks_by_id, spec_checks_by_full_key
    )
    return {
        crit.key
        for crit in spec.criteria
        if crit.verification_mode.value == "manual"
        and crit.checks
        and _is_manual_criterion_satisfied(crit, spec_checks_by_full_key, latest_by_check_id)
    }


def record_review_verdict(  # noqa: PLR0913 - explicit review verdict fields
    uow: UnitOfWork,
    *,
    run_id: RunId,
    task_id: TaskId,
    profile: str,
    verdict: ReviewVerdict,
    tree_digest: str,
    open_blockers: int,
    summary: str,
    ids: IdGenerator,
    now: datetime,
) -> ReviewRecord:
    """Persist a review verdict bound to the owning run, task, expected profile, and target digest."""
    run = uow.repo(RunRepository).get(run_id)
    task = uow.repo(RunTaskRepository).get(task_id)
    if task.run_id != run.id:
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            "review verdict task does not belong to run",
            details={"run_id": str(run_id), "task_id": str(task_id), "task_run_id": str(task.run_id)},
        )
    review_repo = uow.repo(ReviewRepository)
    review_req = review_repo.get_request_by_run(run_id)
    if review_req is not None:
        if tree_digest != review_req.tree_digest:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "review verdict tree_digest does not match requested target tree_digest",
                details={"expected": review_req.tree_digest, "actual": tree_digest},
            )
        if profile != review_req.profile:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "review verdict profile does not match requested review profile",
                details={"expected": review_req.profile, "actual": profile},
            )
    elif task.review_profile is not None and profile != task.review_profile:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "review verdict profile does not match task review_profile",
            details={"expected": task.review_profile, "actual": profile},
        )

    record = ReviewRecord(
        id=ids.new_id(),
        run_id=run_id,
        task_id=task_id,
        profile=profile,
        verdict=verdict,
        tree_digest=tree_digest,
        open_blockers=open_blockers,
        summary=summary,
        recorded_at=now,
        attempt_id=task.current_attempt_id,
    )
    review_repo.add_review(record)
    return record


def run_plan_acceptance(  # noqa: PLR0913 - explicit plan acceptance parameters
    uow: UnitOfWork,
    *,
    run_id: RunId,
    decided_by: PrincipalId,
    ids: IdGenerator,
    now: datetime,
    required_criteria: Sequence[str] = (),
    satisfied_criteria: Sequence[str] = (),
    current_tree_digest: str | None = None,
    criterion_decision_ids: Mapping[str, UUID] = {},
) -> tuple[PlanAcceptanceEvaluation, PlanAcceptanceRecord]:
    """Evaluate and persist ``PlanAcceptance`` for a planned run using proofs from its frozen spec."""
    del satisfied_criteria  # Unbacked caller-supplied criterion names are never trusted as proof.
    run_repo = uow.repo(RunRepository)
    run = run_repo.get(run_id)
    if run.kind is not RunKind.PLAN or run.plan_id is None or run.revision_id is None:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            "PlanAcceptance applies only to planned runs",
            details={"run_id": str(run_id), "kind": run.kind.value},
        )
    bundle = uow.repo(ExecutionBundleRepository).get(run_id)
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    reviews_by_task = {t.id: _resolve_task_reviews(uow, t) for t in tasks}
    checks_by_task = {t.id: _resolve_task_check_proofs(uow, t) for t in tasks}
    gate_criteria = _collect_gate_satisfied_criteria(uow, tasks, bundle.spec_document)
    decision_criteria = _collect_decision_satisfied_criteria(
        uow,
        run_id=run_id,
        workspace_id=run.workspace_id,
        criterion_decision_ids=criterion_decision_ids,
    )
    manual_check_criteria = _collect_manual_check_satisfied_criteria(
        uow,
        run=run,
        tasks=tasks,
        checks_by_task=checks_by_task,
    )
    all_satisfied = tuple(sorted(gate_criteria | decision_criteria | manual_check_criteria))

    evaluation = evaluate_plan_acceptance(
        tasks=tasks,
        reviews_by_task=reviews_by_task,
        checks_by_task=checks_by_task,
        spec_document=bundle.spec_document,
        required_criteria=required_criteria,
        satisfied_criteria=all_satisfied,
        current_tree_digest=current_tree_digest,
    )
    record = PlanAcceptanceRecord(
        id=ids.new_id(),
        workspace_id=run.workspace_id,
        run_id=run_id,
        plan_id=run.plan_id,
        revision_id=run.revision_id,
        accepted=evaluation.accepted,
        reasons=evaluation.reasons,
        decided_by=decided_by,
        decided_at=now,
    )
    full_revision = bundle.config_snapshot.get("planner.acceptance_scope") != "selection"
    if full_revision or not evaluation.accepted:
        uow.repo(PlanAcceptanceRepository).add(record)
    if not evaluation.accepted:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "plan acceptance criteria not met",
            details={"reasons": list(evaluation.reasons)},
        )
    run_repo.save(
        replace(run, status=RunStatus.COMPLETED, updated_at=now, row_version=run.row_version + 1),
        expected_version=run.row_version,
    )
    if full_revision:
        uow.record(PlanAccepted(run_id=run_id, workspace_id=run.workspace_id, accepted=True))
    return evaluation, record


def carry_forward_task_result(
    uow: UnitOfWork,
    *,
    source_task_id: TaskId,
    target_task_id: TaskId,
    ids: IdGenerator,
    now: datetime,
) -> CarryForwardRecord:
    """Carry forward an accepted planned task result across compatible revisions of the same plan."""
    task_repo = uow.repo(RunTaskRepository)
    run_repo = uow.repo(RunRepository)
    source = task_repo.get(source_task_id)
    target = task_repo.get(target_task_id)
    source_run = run_repo.get(source.run_id)
    target_run = run_repo.get(target.run_id)
    if (
        source_run.kind is not RunKind.PLAN
        or target_run.kind is not RunKind.PLAN
        or source_run.workspace_id != target_run.workspace_id
        or source_run.project_id != target_run.project_id
        or source_run.plan_id is None
        or source_run.plan_id != target_run.plan_id
    ):
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "carry-forward is only permitted between planned runs of the same plan",
            details={
                "source_run_kind": source_run.kind.value,
                "target_run_kind": target_run.kind.value,
            },
        )

    output_digest = validate_carry_forward(source, target)

    if target.checks:
        proofs = _resolve_task_check_proofs(uow, source)
        latest_by_check: dict[str, str] = {}
        for chk in proofs:
            latest_by_check[chk.check_key] = chk.outcome
        missing = [ck for ck in target.checks if latest_by_check.get(ck) != "passed"]
        if missing:
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE,
                f"source task lacks passed check proofs required by target: {', '.join(missing)}",
                details={
                    "missing_checks": cast("list[JsonValue]", missing),
                    "source_task_id": str(source.id),
                },
            )

    if target.review_mode == "required":
        reviews = _resolve_task_reviews(uow, source)
        valid_review = any(
            verify_review_tree_freshness(
                rec,
                current_tree_digest=output_digest,
                expected_profile=target.review_profile,
            )
            for rec in reviews
        )
        if not valid_review:
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE,
                "source task lacks a verified green review matching target review profile and output_digest",
                details={"source_task_id": str(source.id), "review_profile": target.review_profile},
            )

    record = CarryForwardRecord(
        id=ids.new_id(),
        workspace_id=target.workspace_id,
        target_run_id=target.run_id,
        target_task_id=target.id,
        source_run_id=source.run_id,
        source_task_id=source.id,
        task_digest=target.task_digest,
        output_digest=output_digest,
        carried_at=now,
    )
    uow.repo(CarryForwardRepository).add(record)
    updated_target = replace(
        target,
        status=TaskStatus.ACCEPTED,
        carried_forward_from_task_id=source.id,
        output_digest=output_digest,
        last_activity_at=now,
        row_version=target.row_version + 1,
    )
    task_repo.save(updated_target, expected_version=target.row_version)
    uow.record(
        ResultCarriedForward(
            run_id=target.run_id,
            workspace_id=target.workspace_id,
            target_task_id=target.id,
            source_task_id=source.id,
            output_digest=output_digest,
        )
    )
    return record


def reserve_budget(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    task_id: TaskId,
    tokens: int,
    cost_microusd: int,
    ids: IdGenerator,
    now: datetime,
) -> tuple[BudgetAccount, BudgetReservation]:
    """Reserve token/USD budget atomically, failing with ``BUDGET_EXHAUSTED`` if insufficient."""
    task = uow.repo(RunTaskRepository).get(task_id)
    if task.run_id != run_id:
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            "budget reservation task does not belong to run",
            details={"run_id": str(run_id), "task_id": str(task_id)},
        )
    repo = uow.repo(BudgetRepository)
    account = repo.get_for_run(run_id)
    if account is None:
        raise NotFound(ErrorCode.NOT_FOUND, "no budget account configured for run")
    check_budget_available(account, tokens=tokens, cost_microusd=cost_microusd)
    updated = replace(
        account,
        reserved_tokens=account.reserved_tokens + tokens,
        reserved_cost_microusd=account.reserved_cost_microusd + cost_microusd,
        row_version=account.row_version + 1,
    )
    reservation = BudgetReservation(
        id=ids.new_id(),
        account_id=account.id,
        run_id=run_id,
        task_id=task_id,
        tokens=tokens,
        cost_microusd=cost_microusd,
        released=False,
        created_at=now,
    )
    repo.save_account(updated, expected_version=account.row_version)
    repo.add_reservation(reservation)
    return updated, reservation


def consume_budget(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    tokens: int,
    cost_microusd: int,
    release_reservation_id: UUID | None = None,
    released_tokens: int = 0,
    released_cost_microusd: int = 0,
) -> BudgetAccount:
    """Commit token/USD consumption against a run's budget account, releasing reservations atomically."""
    if tokens < 0 or cost_microusd < 0 or released_tokens < 0 or released_cost_microusd < 0:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "budget consumption and release amounts must be non-negative",
        )
    if release_reservation_id is None and (released_tokens > 0 or released_cost_microusd > 0):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "releasing reserved budget requires an active release_reservation_id",
            details={"field": "release_reservation_id"},
        )

    repo = uow.repo(BudgetRepository)
    account = repo.get_for_run(run_id)
    if account is None:
        raise NotFound(ErrorCode.NOT_FOUND, "no budget account configured for run")

    actual_released_tokens = 0
    actual_released_cost = 0
    if release_reservation_id is not None:
        try:
            existing = repo.get_reservation(release_reservation_id)
        except NotFound as exc:
            raise PreconditionFailed(
                ErrorCode.INVALID_TRANSITION,
                "budget reservation not found, does not belong to account/run, or is already released",
                details={
                    "reservation_id": str(release_reservation_id),
                    "account_id": str(account.id),
                    "run_id": str(run_id),
                },
            ) from exc
        if existing.account_id != account.id or existing.run_id != run_id or existing.released:
            raise PreconditionFailed(
                ErrorCode.INVALID_TRANSITION,
                "budget reservation not found, does not belong to account/run, or is already released",
                details={
                    "reservation_id": str(release_reservation_id),
                    "account_id": str(account.id),
                    "run_id": str(run_id),
                },
            )
        if released_tokens and released_tokens != existing.tokens:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "released_tokens does not match reservation tokens",
                details={"expected": existing.tokens, "actual": released_tokens},
            )
        if released_cost_microusd and released_cost_microusd != existing.cost_microusd:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "released_cost_microusd does not match reservation cost_microusd",
                details={"expected": existing.cost_microusd, "actual": released_cost_microusd},
            )
        if (
            account.reserved_tokens < existing.tokens
            or account.reserved_cost_microusd < existing.cost_microusd
        ):
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                "reserved budget counter underflow",
                details={"account_id": str(account.id)},
            )
        reservation = repo.release_reservation(
            release_reservation_id,
            account_id=account.id,
            run_id=run_id,
            expected_tokens=existing.tokens,
            expected_cost_microusd=existing.cost_microusd,
        )
        actual_released_tokens = reservation.tokens
        actual_released_cost = reservation.cost_microusd

    updated = replace(
        account,
        used_tokens=account.used_tokens + tokens,
        reserved_tokens=account.reserved_tokens - actual_released_tokens,
        used_cost_microusd=account.used_cost_microusd + cost_microusd,
        reserved_cost_microusd=account.reserved_cost_microusd - actual_released_cost,
        row_version=account.row_version + 1,
    )
    repo.save_account(updated, expected_version=account.row_version)
    return updated


def open_decision_request(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    task_id: TaskId,
    prompt: str,
    options: Sequence[str],
    ids: IdGenerator,
    now: datetime,
    criterion_id: str | None = None,
) -> DecisionRequest:
    """Create an open inbox decision request and move the owning task to ``AWAITING_DECISION``."""
    if not prompt.strip():
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "decision request requires a non-empty prompt")
    normalized_criterion: str | None = None
    if criterion_id is not None:
        normalized_criterion = criterion_id.strip()
        if not normalized_criterion:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "criterion_id must be non-empty when provided",
                details={"field": "criterion_id"},
            )
    run = uow.repo(RunRepository).get(run_id)
    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(task_id)
    if task.run_id != run.id or task.workspace_id != run.workspace_id:
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            "decision request task does not belong to run",
            details={"run_id": str(run_id), "task_id": str(task_id), "task_run_id": str(task.run_id)},
        )
    request = DecisionRequest(
        id=ids.new_id(),
        workspace_id=run.workspace_id,
        project_id=run.project_id,
        run_id=run_id,
        task_id=task_id,
        prompt=prompt.strip(),
        options=tuple(options),
        status=DecisionRequestStatus.OPEN,
        created_at=now,
        criterion_id=normalized_criterion,
    )
    uow.repo(InboxRepository).add_request(request)
    task_repo.save(
        replace(
            task,
            status=TaskStatus.AWAITING_DECISION,
            last_activity_at=now,
            row_version=task.row_version + 1,
        ),
        expected_version=task.row_version,
    )
    uow.record(
        DecisionRequested(
            run_id=run_id,
            workspace_id=run.workspace_id,
            task_id=task_id,
            request_id=request.id,
        )
    )
    return request


def answer_decision_request(
    uow: UnitOfWork,
    *,
    request_id: UUID,
    answered_by: PrincipalId,
    chosen_option: str,
    rationale: str,
    ids: IdGenerator,
    now: datetime,
) -> tuple[DecisionRequest, DecisionAnswer]:
    """Answer an open inbox decision request and unblock the waiting task."""
    inbox = uow.repo(InboxRepository)
    req = inbox.get_request(request_id)
    if req.status is not DecisionRequestStatus.OPEN:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"decision request {request_id} is already {req.status.value}",
        )
    if req.options and chosen_option not in req.options:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"chosen_option {chosen_option!r} is not among {list(req.options)}",
            details={"field": "chosen_option"},
        )
    if not chosen_option.strip():
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "chosen_option must be non-empty",
            details={"field": "chosen_option"},
        )
    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(req.task_id)
    if task.run_id != req.run_id:
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            "decision request task no longer matches run",
            details={"request_id": str(request_id), "run_id": str(req.run_id), "task_id": str(req.task_id)},
        )

    answer = DecisionAnswer(
        id=ids.new_id(),
        request_id=request_id,
        answered_by=answered_by,
        chosen_option=chosen_option,
        rationale=rationale,
        answered_at=now,
    )
    updated_req = replace(
        req,
        status=DecisionRequestStatus.ANSWERED,
        answered_at=now,
        row_version=req.row_version + 1,
    )
    inbox.save_request(updated_req, expected_version=req.row_version)
    inbox.add_answer(answer)

    next_status = TaskStatus.FAILED if chosen_option == "fail" else TaskStatus.READY
    task_repo.save(
        replace(task, status=next_status, last_activity_at=now, row_version=task.row_version + 1),
        expected_version=task.row_version,
    )
    uow.record(
        DecisionAnswered(
            run_id=req.run_id,
            workspace_id=req.workspace_id,
            task_id=req.task_id,
            request_id=request_id,
            chosen_option=chosen_option,
        )
    )
    return updated_req, answer


def complete_run_if_terminal(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    actor_id: PrincipalId,
    ids: IdGenerator,
    now: datetime,
) -> Run:
    """Finalize ``RunStatus`` when all tasks in an active planned run reach a terminal status."""
    run_repo = uow.repo(RunRepository)
    run = run_repo.get(run_id)
    if run.kind is not RunKind.PLAN or run.status in {
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }:
        return run
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    if not tasks or any(t.status not in TERMINAL_TASK_STATUSES for t in tasks):
        return run
    if any(t.status in {TaskStatus.FAILED, TaskStatus.CANCELLED} for t in tasks):
        updated = replace(run, status=RunStatus.FAILED, updated_at=now, row_version=run.row_version + 1)
        run_repo.save(updated, expected_version=run.row_version)
        return updated
    evaluation, _record = run_plan_acceptance(
        uow,
        run_id=run_id,
        decided_by=actor_id,
        ids=ids,
        now=now,
    )
    if not evaluation.accepted:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "plan acceptance criteria not met",
            details={"reasons": list(evaluation.reasons)},
        )
    return run_repo.get(run_id)
