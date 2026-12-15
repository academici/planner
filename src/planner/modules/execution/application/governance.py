"""Governance application commands: PlanAcceptance, carry-forward, budgets, inbox, reviews."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import PrincipalId, RunId, TaskId
from planner.kernel.ports_uow import UnitOfWork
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
)
from planner.modules.execution.domain.models import RunKind, RunStatus, TaskStatus
from planner.modules.execution.ports import (
    BudgetRepository,
    CarryForwardRepository,
    InboxRepository,
    PlanAcceptanceRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)

__all__ = [
    "answer_decision_request",
    "carry_forward_task_result",
    "consume_budget",
    "open_decision_request",
    "record_review_verdict",
    "reserve_budget",
    "run_plan_acceptance",
]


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
    )
    uow.repo(ReviewRepository).add_review(record)
    return record


def run_plan_acceptance(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    decided_by: PrincipalId,
    ids: IdGenerator,
    now: datetime,
    required_criteria: Sequence[str] = (),
    satisfied_criteria: Sequence[str] = (),
    current_tree_digest: str | None = None,
) -> tuple[PlanAcceptanceEvaluation, PlanAcceptanceRecord]:
    """Evaluate and persist ``PlanAcceptance`` for a planned run; fail closed on missing criteria/reviews."""
    run_repo = uow.repo(RunRepository)
    run = run_repo.get(run_id)
    if run.kind is not RunKind.PLAN or run.plan_id is None or run.revision_id is None:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            "PlanAcceptance applies only to planned runs",
            details={"run_id": str(run_id), "kind": run.kind.value},
        )
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    review_repo = uow.repo(ReviewRepository)
    reviews_by_task = {t.id: review_repo.list_for_task(t.id) for t in tasks}
    evaluation = evaluate_plan_acceptance(
        tasks=tasks,
        reviews_by_task=reviews_by_task,
        required_criteria=required_criteria,
        satisfied_criteria=satisfied_criteria,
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
    """Carry forward an accepted task result across revisions when contract digest & entity match."""
    task_repo = uow.repo(RunTaskRepository)
    source = task_repo.get(source_task_id)
    target = task_repo.get(target_task_id)
    output_digest = validate_carry_forward(source, target)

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
    repo = uow.repo(BudgetRepository)
    account = repo.get_for_run(run_id)
    if account is None:
        raise PreconditionFailed(ErrorCode.NOT_FOUND, "no budget account configured for run")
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
    """Commit actual token/USD consumption against a run's budget account."""
    repo = uow.repo(BudgetRepository)
    account = repo.get_for_run(run_id)
    if account is None:
        raise PreconditionFailed(ErrorCode.NOT_FOUND, "no budget account configured for run")
    next_reserved_tokens = max(0, account.reserved_tokens - released_tokens)
    next_reserved_cost = max(0, account.reserved_cost_microusd - released_cost_microusd)
    updated = replace(
        account,
        used_tokens=account.used_tokens + tokens,
        reserved_tokens=next_reserved_tokens,
        used_cost_microusd=account.used_cost_microusd + cost_microusd,
        reserved_cost_microusd=next_reserved_cost,
        row_version=account.row_version + 1,
    )
    repo.save_account(updated, expected_version=account.row_version)
    if release_reservation_id is not None:
        repo.release_reservation(release_reservation_id)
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
) -> DecisionRequest:
    """Create an open inbox decision request and move the task to ``AWAITING_DECISION``."""
    if not prompt.strip() or not options:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "decision request requires prompt and options")
    run = uow.repo(RunRepository).get(run_id)
    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(task_id)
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
        raise Conflict(
            ErrorCode.INVALID_TRANSITION,
            f"decision request {request_id} is already {req.status.value}",
        )
    if chosen_option not in req.options:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"chosen_option {chosen_option!r} is not among {list(req.options)}",
            details={"field": "chosen_option"},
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

    task_repo = uow.repo(RunTaskRepository)
    task = task_repo.get(req.task_id)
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
