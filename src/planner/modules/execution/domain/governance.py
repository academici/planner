"""Governance models: PlanAcceptance, carry-forward, budgets, inbox decisions, and review freshness."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, cast
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed, ValidationFailed
from planner.kernel.ids import (
    AttemptId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    TaskId,
    WorkspaceId,
)

from .models import TERMINAL_TASK_STATUSES, CheckExecution, RunTask, TaskStatus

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
    "extract_spec_acceptance_requirements",
    "validate_carry_forward",
    "verify_review_tree_freshness",
]

_DIGEST_RE: Final = re.compile(r"sha256:[0-9a-f]{64}")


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
    criterion_id: str | None = None

    def __post_init__(self) -> None:
        if self.criterion_id is not None:
            normalized = self.criterion_id.strip()
            if not normalized:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "criterion_id must be non-empty when provided",
                    details={"field": "criterion_id"},
                )
            object.__setattr__(self, "criterion_id", normalized)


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
    attempt_id: AttemptId | None = None

    def __post_init__(self) -> None:
        if not _DIGEST_RE.fullmatch(self.tree_digest):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "review tree_digest must be sha256:<64 hex>",
                details={"field": "tree_digest"},
            )
        if not self.profile.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "review profile must be non-empty")
        if self.open_blockers < 0:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "open_blockers must be non-negative")


def verify_review_tree_freshness(
    review: ReviewRecord,
    *,
    current_tree_digest: str,
    expected_profile: str | None = None,
) -> bool:
    """A review verdict confirms the current tree only if digest, verdict, blockers, and profile match."""
    return (
        review.tree_digest == current_tree_digest
        and review.verdict is ReviewVerdict.GREEN
        and review.open_blockers == 0
        and (expected_profile is None or review.profile == expected_profile)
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
    if source.id == target.id:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "cannot carry forward a task into itself",
            details={"task_id": str(source.id)},
        )
    if target.status in TERMINAL_TASK_STATUSES:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "cannot carry forward into a terminal target task",
            details={"target_task_id": str(target.id), "status": target.status.value},
        )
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
    if (
        source.plan_id is None
        or target.plan_id is None
        or source.revision_id is None
        or target.revision_id is None
        or source.workspace_id != target.workspace_id
        or source.plan_id != target.plan_id
    ):
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "carry-forward requires planned tasks belonging to compatible revisions of the same plan",
            details={
                "source_plan_id": None if source.plan_id is None else str(source.plan_id),
                "target_plan_id": None if target.plan_id is None else str(target.plan_id),
            },
        )
    if (
        source.spec_entity_id is None
        or target.spec_entity_id is None
        or source.spec_entity_kind is None
        or target.spec_entity_kind is None
        or target.spec_entity_id != source.spec_entity_id
        or target.spec_entity_kind != source.spec_entity_kind
    ):
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "carry-forward requires non-null matching specification entity identity",
            details={
                "source_entity_id": None if source.spec_entity_id is None else str(source.spec_entity_id),
                "target_entity_id": None if target.spec_entity_id is None else str(target.spec_entity_id),
            },
        )
    if source.kind is not target.kind:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "carry-forward requires matching task kind",
            details={"source_kind": source.kind.value, "target_kind": target.kind.value},
        )
    if source.task_digest != target.task_digest:
        raise PreconditionFailed(
            ErrorCode.NOT_ACCEPTABLE,
            "task contract digest changed; carry-forward rejected",
            details={"source_digest": source.task_digest, "target_digest": target.task_digest},
        )
    return source.output_digest


def extract_spec_acceptance_requirements(
    spec_document: Mapping[str, Any],
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], tuple[str, ...], tuple[str, ...]]:
    """Extract required checks, review profiles, criteria, and task keys from frozen ``ExecutionSpec``."""
    checks_by_key: dict[str, tuple[str, ...]] = {}
    review_profile_by_key: dict[str, str] = {}
    criteria: list[str] = []
    seen_criteria: set[str] = set()
    task_keys: list[str] = []

    raw_tasks = cast("Sequence[Mapping[str, Any]]", spec_document.get("tasks", ()))
    for task_obj in raw_tasks:
        tkey = str(task_obj.get("task_key", ""))
        if not tkey:
            continue
        task_keys.append(tkey)
        raw_checks = cast("Sequence[str]", task_obj.get("checks", ()))
        if raw_checks:
            checks_by_key[tkey] = tuple(str(c) for c in raw_checks)
        if task_obj.get("review_required") is True:
            reviewer_profile: str | None = None
            raw_steps = cast("Sequence[Mapping[str, Any]]", task_obj.get("steps", ()))
            for step in raw_steps:
                if step.get("kind") == "agent_review" and step.get("profile"):
                    reviewer_profile = str(step["profile"])
                    break
            review_profile_by_key[tkey] = reviewer_profile or str(task_obj.get("profile", "reviewer"))
        for condition in task_obj.get("completion_conditions", ()):
            if condition.get("required") and str(condition.get("condition_id", "")).startswith("criterion:"):
                crit = str(condition["target"])
                if crit not in seen_criteria:
                    seen_criteria.add(crit)
                    criteria.append(crit)

    return checks_by_key, review_profile_by_key, tuple(criteria), tuple(task_keys)


@dataclass(frozen=True, slots=True)
class PlanAcceptanceEvaluation:
    """Result of checking a planned run's tasks, checks, reviews, and criteria for PlanAcceptance."""

    accepted: bool
    missing_task_keys: tuple[str, ...]
    unreviewed_task_keys: tuple[str, ...]
    missing_criteria: tuple[str, ...]
    reasons: tuple[str, ...]
    missing_checks: tuple[str, ...] = ()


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
    checks_by_task: Mapping[TaskId, Sequence[CheckExecution]] = {},
    spec_document: Mapping[str, Any] | None = None,
    required_criteria: Sequence[str] = (),
    satisfied_criteria: Sequence[str] = (),
    current_tree_digest: str | None = None,
) -> PlanAcceptanceEvaluation:
    """Verify PlanAcceptance invariants across tasks, checks, required reviews, and criteria."""
    missing_tasks: list[str] = []
    unreviewed_tasks: list[str] = []
    missing_checks: list[str] = []
    reasons: list[str] = []

    spec_checks_by_key: dict[str, tuple[str, ...]] = {}
    spec_review_profile_by_key: dict[str, str] = {}
    spec_criteria: tuple[str, ...] = ()
    spec_task_keys: tuple[str, ...] = ()
    if spec_document is not None:
        (
            spec_checks_by_key,
            spec_review_profile_by_key,
            spec_criteria,
            spec_task_keys,
        ) = extract_spec_acceptance_requirements(spec_document)

    tasks_by_key = {t.display_key: t for t in tasks}
    for req_key in spec_task_keys:
        if req_key not in tasks_by_key:
            missing_tasks.append(req_key)
            reasons.append(f"spec task {req_key} is missing from run")

    for task in tasks:
        if task.status is not TaskStatus.ACCEPTED:
            missing_tasks.append(task.display_key)
            reasons.append(f"task {task.display_key} is {task.status.value}, not accepted")
            continue

        req_checks = tuple(dict.fromkeys((*task.checks, *spec_checks_by_key.get(task.display_key, ()))))
        if req_checks:
            executed = checks_by_task.get(task.id, ())
            latest_by_check: dict[str, str] = {}
            for rec in executed:
                latest_by_check[rec.check_key] = rec.outcome
            for chk_key in req_checks:
                if latest_by_check.get(chk_key) != "passed":
                    missing_checks.append(f"{task.display_key}:{chk_key}")
                    reasons.append(f"task {task.display_key} lacks passed check proof for {chk_key}")

        review_required = task.review_mode == "required" or task.display_key in spec_review_profile_by_key
        if review_required:
            expected_profile = spec_review_profile_by_key.get(task.display_key) or task.review_profile
            expected_digest = current_tree_digest or task.output_digest
            if expected_digest is None:
                unreviewed_tasks.append(task.display_key)
                reasons.append(f"task {task.display_key} requires current_tree_digest to verify fresh review")
            else:
                task_reviews = reviews_by_task.get(task.id, ())
                latest = next(
                    (
                        rec
                        for rec in reversed(task_reviews)
                        if task.carried_forward_from_task_id
                        or rec.attempt_id in (None, task.current_attempt_id)
                    ),
                    None,
                )
                valid = latest is not None and verify_review_tree_freshness(
                    latest, current_tree_digest=expected_digest, expected_profile=expected_profile
                )
                if not valid:
                    unreviewed_tasks.append(task.display_key)
                    reasons.append(
                        f"task {task.display_key} lacks a fresh green review matching profile "
                        f"{expected_profile!r} and digest {expected_digest}"
                    )

    all_required_criteria = tuple(dict.fromkeys((*spec_criteria, *required_criteria)))
    satisfied = set(satisfied_criteria)
    missing_criteria = tuple(c for c in all_required_criteria if c not in satisfied)
    reasons.extend(f"acceptance criterion {crit} is not satisfied" for crit in missing_criteria)

    return PlanAcceptanceEvaluation(
        accepted=not reasons,
        missing_task_keys=tuple(missing_tasks),
        unreviewed_task_keys=tuple(unreviewed_tasks),
        missing_criteria=missing_criteria,
        reasons=tuple(reasons),
        missing_checks=tuple(missing_checks),
    )
