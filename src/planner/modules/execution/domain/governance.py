"""Governance models: PlanAcceptance, carry-forward, budgets, inbox decisions, and review freshness."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed, ValidationFailed
from planner.kernel.ids import PlanId, PrincipalId, ProjectId, RevisionId, RunId, TaskId, WorkspaceId

from .models import RunTask, TaskStatus

__all__ = [
    "BudgetAccount",
    "BudgetReservation",
    "CarryForwardRecord",
    "DecisionAnswer",
    "DecisionRequest",
    "DecisionRequestStatus",
    "PlanAcceptanceEvaluation",
    "PlanAcceptanceRecord",
    "ReviewRecord",
    "ReviewRequestRecord",
    "ReviewVerdict",
    "check_budget_available",
    "evaluate_plan_acceptance",
    "validate_carry_forward",
    "verify_review_tree_freshness",
]


class ReviewVerdict(StrEnum):
    GREEN = "green"
    ATTENTION = "attention"
    RED = "red"


class DecisionRequestStatus(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class BudgetAccount:
    """Budget ceiling and consumption counters for a run or project."""

    id: UUID
    workspace_id: WorkspaceId
    project_id: ProjectId
    run_id: RunId | None
    max_tokens: int
    used_tokens: int
    reserved_tokens: int
    max_cost_microusd: int
    used_cost_microusd: int
    reserved_cost_microusd: int
    row_version: int = 1

    @property
    def available_tokens(self) -> int:
        return self.max_tokens - self.used_tokens - self.reserved_tokens

    @property
    def available_cost_microusd(self) -> int:
        return self.max_cost_microusd - self.used_cost_microusd - self.reserved_cost_microusd


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    id: UUID
    account_id: UUID
    run_id: RunId
    task_id: TaskId
    tokens: int
    cost_microusd: int
    released: bool
    created_at: datetime


def check_budget_available(account: BudgetAccount, *, tokens: int, cost_microusd: int = 0) -> None:
    """Enforce hard budget ceilings before admitting a new agent stage."""
    if tokens < 0 or cost_microusd < 0:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "budget request must be non-negative")
    if account.available_tokens < tokens or account.available_cost_microusd < cost_microusd:
        raise PreconditionFailed(
            ErrorCode.BUDGET_EXHAUSTED,
            "run budget exhausted",
            details={
                "account_id": str(account.id),
                "available_tokens": account.available_tokens,
                "requested_tokens": tokens,
                "available_cost_microusd": account.available_cost_microusd,
                "requested_cost_microusd": cost_microusd,
            },
        )


@dataclass(frozen=True, slots=True)
class DecisionRequest:
    """Inbox escalation requiring an explicit human/operator decision."""

    id: UUID
    workspace_id: WorkspaceId
    project_id: ProjectId
    run_id: RunId
    task_id: TaskId
    prompt: str
    options: tuple[str, ...]
    status: DecisionRequestStatus
    created_at: datetime
    answered_at: datetime | None = None
    row_version: int = 1


@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    id: UUID
    request_id: UUID
    answered_by: PrincipalId
    chosen_option: str
    rationale: str
    answered_at: datetime


@dataclass(frozen=True, slots=True)
class ReviewRequestRecord:
    """Persisted metadata for a standalone or plan-linked review request."""

    id: UUID
    workspace_id: WorkspaceId
    project_id: ProjectId
    run_id: RunId
    plan_id: PlanId | None
    revision_id: RevisionId | None
    repository: str
    tree_digest: str
    base_ref: str | None
    head_ref: str | None
    working_tree: bool
    profile: str
    idempotency_key: str | None
    request_digest: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    """Recorded review verdict bound to the exact tree/artifact digest reviewed."""

    id: UUID
    run_id: RunId
    task_id: TaskId
    profile: str
    verdict: ReviewVerdict
    tree_digest: str
    open_blockers: int
    summary: str
    recorded_at: datetime


def verify_review_tree_freshness(
    review: ReviewRecord,
    *,
    current_tree_digest: str,
) -> bool:
    """A review verdict confirms the current tree only if the tree digest has not changed."""
    return (
        review.tree_digest == current_tree_digest
        and review.verdict is ReviewVerdict.GREEN
        and review.open_blockers == 0
    )


@dataclass(frozen=True, slots=True)
class CarryForwardRecord:
    """Immutable audit link carrying forward an accepted task result across revisions."""

    id: UUID
    workspace_id: WorkspaceId
    target_run_id: RunId
    target_task_id: TaskId
    source_run_id: RunId
    source_task_id: TaskId
    task_digest: str
    output_digest: str
    carried_at: datetime


def validate_carry_forward(source: RunTask, target: RunTask) -> str:
    """Validate that ``source`` can safely be carried forward into ``target``; returns ``output_digest``."""
    if source.status is not TaskStatus.ACCEPTED:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "only accepted task results may be carried forward",
            details={"source_task_id": str(source.id), "status": source.status.value},
        )
    if source.output_digest is None:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "source task has no verified output_digest for carry-forward",
            details={"source_task_id": str(source.id)},
        )
    if source.spec_entity_id is not None and target.spec_entity_id != source.spec_entity_id:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "carry-forward requires matching specification entity identity",
            details={
                "source_entity_id": str(source.spec_entity_id),
                "target_entity_id": None if target.spec_entity_id is None else str(target.spec_entity_id),
            },
        )
    if source.task_digest != target.task_digest:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "task contract digest changed; carry-forward rejected",
            details={"source_digest": source.task_digest, "target_digest": target.task_digest},
        )
    return source.output_digest


@dataclass(frozen=True, slots=True)
class PlanAcceptanceEvaluation:
    """Result of checking a planned run's tasks, reviews, and criteria for PlanAcceptance."""

    accepted: bool
    missing_task_keys: tuple[str, ...]
    unreviewed_task_keys: tuple[str, ...]
    missing_criteria: tuple[str, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PlanAcceptanceRecord:
    id: UUID
    workspace_id: WorkspaceId
    run_id: RunId
    plan_id: PlanId
    revision_id: RevisionId
    accepted: bool
    reasons: tuple[str, ...]
    decided_by: PrincipalId
    decided_at: datetime


def evaluate_plan_acceptance(
    *,
    tasks: Sequence[RunTask],
    reviews_by_task: Mapping[TaskId, Sequence[ReviewRecord]],
    required_criteria: Sequence[str] = (),
    satisfied_criteria: Sequence[str] = (),
    current_tree_digest: str | None = None,
) -> PlanAcceptanceEvaluation:
    """Verify PlanAcceptance invariants across all tasks, required reviews, and criteria."""
    missing_tasks: list[str] = []
    unreviewed_tasks: list[str] = []
    reasons: list[str] = []

    for task in tasks:
        if task.status is not TaskStatus.ACCEPTED:
            missing_tasks.append(task.display_key)
            reasons.append(f"task {task.display_key} is {task.status.value}, not accepted")
            continue
        if task.review_mode == "required":
            task_reviews = reviews_by_task.get(task.id, ())
            valid = any(
                rec.verdict is ReviewVerdict.GREEN
                and rec.open_blockers == 0
                and (current_tree_digest is None or rec.tree_digest == current_tree_digest)
                for rec in task_reviews
            )
            if not valid:
                unreviewed_tasks.append(task.display_key)
                reasons.append(f"task {task.display_key} lacks a fresh green review")

    satisfied = set(satisfied_criteria)
    missing_criteria = tuple(c for c in required_criteria if c not in satisfied)
    reasons.extend(f"acceptance criterion {crit} is not satisfied" for crit in missing_criteria)

    return PlanAcceptanceEvaluation(
        accepted=not reasons,
        missing_task_keys=tuple(missing_tasks),
        unreviewed_task_keys=tuple(unreviewed_tasks),
        missing_criteria=missing_criteria,
        reasons=tuple(reasons),
    )
