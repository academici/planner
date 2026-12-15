"""Clean ``ExecutionSpec`` v1 builders for ad-hoc requests and standalone reviews.

Replaces legacy SKM hacks:
- Ad-hoc runs produce a clean ``ExecutionSpec(mode="ad_hoc")`` without ``quick-fix``.
- Standalone reviews produce a clean ``ExecutionSpec(mode="review_only")`` without creating a
  dummy service plan/revision or synthetic ``P1.1`` task, while preserving tree-digest binding,
  read-only scope, profile binding, and idempotency.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.modules.planning.public import (
    CompletionConditionSpec,
    ExecutionLimitsSpec,
    ExecutionOriginSpec,
    ExecutionSpec,
    ExecutionStepSpec,
    ExecutionTaskSpec,
    ResourceRefSpec,
    validate_execution_spec,
)

from .models import canonical_digest

__all__ = [
    "AdhocRequestInput",
    "ReviewRequestInput",
    "ReviewTarget",
    "build_adhoc_execution_spec",
    "build_review_execution_spec",
    "compute_task_digest",
]

_DIGEST_RE: Final = re.compile(r"sha256:[0-9a-f]{64}")
_FORBIDDEN_ADHOC_PROFILES: Final = frozenset({"quick-fix", "quick_fix"})
_FORBIDDEN_REVIEW_TASK_KEYS: Final = frozenset({"P1.1", "p1.1"})


def _bounded(text: str, limit: int) -> str:
    stripped = text.strip()
    return stripped if len(stripped) <= limit else stripped[:limit]


def compute_task_digest(
    *,
    task_key: str,
    profile: str,
    instruction_text: str,
    write_scope: Sequence[str],
    checks: Sequence[str],
    review_required: bool,
) -> str:
    """Canonical digest of a task's execution contract (used for carry-forward validation)."""
    return canonical_digest(
        {
            "task_key": task_key,
            "profile": profile,
            "instruction_text": instruction_text,
            "write_scope": list(write_scope),
            "checks": list(checks),
            "review_required": review_required,
        }
    )


@dataclass(frozen=True, slots=True)
class AdhocRequestInput:
    """Clean input for ``run_adhoc`` (no plan draft, no revision, no ``quick-fix``)."""

    request_id: str
    title: str
    instruction_text: str
    profile: str = "executor"
    work_kind: str = "code"
    write_scope: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    materials: tuple[ResourceRefSpec, ...] = ()
    limits: ExecutionLimitsSpec = field(
        default_factory=lambda: ExecutionLimitsSpec(
            max_attempts=2,
            max_rework_rounds=1,
            max_review_rounds=0,
            timeout_seconds=1800,
        )
    )
    task_key: str = "adhoc-1"

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ad-hoc title must be non-empty")
        if not self.instruction_text.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ad-hoc instruction_text must be non-empty")
        if self.profile.strip().lower() in _FORBIDDEN_ADHOC_PROFILES:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "legacy 'quick-fix' binding is removed; specify a real agent profile",
                details={"field": "profile", "profile": self.profile},
            )
        normalized_key = self.task_key.strip()
        if not normalized_key:
            normalized_key = "adhoc-1"
        object.__setattr__(self, "task_key", normalized_key)


@dataclass(frozen=True, slots=True)
class ReviewTarget:
    """Immutable target snapshot for standalone reviews (commit range or working tree + tree digest)."""

    repository: str
    tree_digest: str
    base_ref: str | None = None
    head_ref: str | None = None
    working_tree: bool = False

    def __post_init__(self) -> None:
        if not self.repository.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "review target repository must be non-empty")
        if not _DIGEST_RE.fullmatch(self.tree_digest):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "review target tree_digest must be sha256:<64 hex>",
                details={"field": "tree_digest"},
            )
        if not self.working_tree and not (self.base_ref and self.head_ref):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "commit-range review target requires both base_ref and head_ref",
            )


@dataclass(frozen=True, slots=True)
class ReviewRequestInput:
    """Clean input for standalone ``request_review`` (no dummy revision, no ``P1.1``)."""

    request_id: str
    title: str
    target: ReviewTarget
    profile: str = "reviewer"
    focus_instructions: str = ""
    materials: tuple[ResourceRefSpec, ...] = ()
    limits: ExecutionLimitsSpec = field(
        default_factory=lambda: ExecutionLimitsSpec(
            max_attempts=2,
            max_rework_rounds=0,
            max_review_rounds=1,
            timeout_seconds=1800,
        )
    )
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "review title must be non-empty")
        if not self.profile.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "review profile must be non-empty")


def build_adhoc_execution_spec(req: AdhocRequestInput) -> ExecutionSpec:
    """Build and validate a clean ``ExecutionSpec(mode='ad_hoc')`` without ``quick-fix``."""
    task_key = _bounded(req.task_key or "adhoc-1", 128)
    steps: list[ExecutionStepSpec] = [
        ExecutionStepSpec(
            step_id="execute",
            kind="agent_step",
            depends_on=(),
            profile=_bounded(req.profile, 128),
            instruction_text=req.instruction_text.strip(),
        )
    ]
    conditions: list[CompletionConditionSpec] = [
        CompletionConditionSpec(
            condition_id=f"{_bounded(task_key, 100)}-steps",
            kind="all_steps_succeeded",
            required=True,
            description=f"Ad-hoc task {task_key} steps succeeded",
            target=task_key,
        )
    ]
    if req.checks:
        steps.append(
            ExecutionStepSpec(
                step_id="run-checks",
                kind="run_checks",
                depends_on=("execute",),
                checks=req.checks,
            )
        )
        conditions.append(
            CompletionConditionSpec(
                condition_id=f"{_bounded(task_key, 100)}-checks",
                kind="checks_passed",
                required=True,
                description=f"Checks passed for {task_key}",
                target=task_key,
            )
        )

    task = ExecutionTaskSpec(
        task_key=task_key,
        title=_bounded(req.title, 256),
        depends_on=(),
        profile=_bounded(req.profile, 128),
        write_scope=req.write_scope,
        checks=req.checks,
        review_required=False,
        instruction_text=req.instruction_text.strip(),
        steps=tuple(steps),
        completion_conditions=tuple(conditions),
    )
    origin = ExecutionOriginSpec(
        source="planner_adhoc",
        ref_id=_bounded(req.request_id, 128),
    )
    spec_id = _bounded(f"adhoc-{req.request_id}", 128)
    root_conditions = (
        CompletionConditionSpec(
            condition_id="all-tasks-succeeded",
            kind="all_tasks_succeeded",
            required=True,
            description="Ad-hoc task succeeded",
        ),
    )
    digest_basis = {
        "schema_version": "v1",
        "spec_id": spec_id,
        "mode": "ad_hoc",
        "origin": origin.to_dict(),
        "tasks": [task.to_dict()],
        "materials": [mat.to_dict() for mat in req.materials],
        "limits": req.limits.to_dict(),
        "completion_conditions": [cond.to_dict() for cond in root_conditions],
    }
    spec = ExecutionSpec(
        schema_version="v1",
        spec_id=spec_id,
        mode="ad_hoc",
        origin=origin,
        tasks=(task,),
        materials=req.materials,
        limits=req.limits,
        completion_conditions=root_conditions,
        spec_digest=canonical_digest(digest_basis),
    )
    validate_execution_spec(spec)
    return spec


def build_review_execution_spec(req: ReviewRequestInput) -> ExecutionSpec:
    """Build and validate a clean ``ExecutionSpec(mode='review_only')`` with no dummy revision or ``P1.1``."""
    task_key = _bounded(f"review-{req.request_id[:24]}", 128)
    if task_key in _FORBIDDEN_REVIEW_TASK_KEYS:
        task_key = "review-standalone"

    target_desc = (
        f"working tree snapshot ({req.target.tree_digest})"
        if req.target.working_tree
        else f"commits {req.target.base_ref}..{req.target.head_ref} ({req.target.tree_digest})"
    )
    lines = [
        f"Standalone read-only review: {req.title.strip()}",
        f"Repository: {req.target.repository}",
        f"Target: {target_desc}",
        f"Profile: {req.profile}",
    ]
    if req.focus_instructions.strip():
        lines.append(req.focus_instructions.strip())
    instruction_text = "\n".join(lines)

    steps = (
        ExecutionStepSpec(
            step_id="agent-review",
            kind="agent_review",
            depends_on=(),
            profile=_bounded(req.profile, 128),
            instruction_text=instruction_text,
        ),
    )
    task_conditions = (
        CompletionConditionSpec(
            condition_id=f"{_bounded(task_key, 100)}-review",
            kind="review_approved",
            required=True,
            description=f"Standalone review completed for {req.target.repository}",
            target=task_key,
        ),
    )
    task = ExecutionTaskSpec(
        task_key=task_key,
        title=_bounded(req.title, 256),
        depends_on=(),
        profile=_bounded(req.profile, 128),
        write_scope=(),
        checks=(),
        review_required=True,
        instruction_text=instruction_text,
        steps=steps,
        completion_conditions=task_conditions,
    )
    origin = ExecutionOriginSpec(
        source="api",
        ref_id=_bounded(req.request_id, 128),
        revision_digest=req.target.tree_digest,
    )
    spec_id = _bounded(f"review-{req.request_id}", 128)
    root_conditions = (
        CompletionConditionSpec(
            condition_id="review-completed",
            kind="review_approved",
            required=True,
            description="Standalone review produced a verified verdict",
        ),
    )
    digest_basis = {
        "schema_version": "v1",
        "spec_id": spec_id,
        "mode": "review_only",
        "origin": origin.to_dict(),
        "tasks": [task.to_dict()],
        "materials": [mat.to_dict() for mat in req.materials],
        "limits": req.limits.to_dict(),
        "completion_conditions": [cond.to_dict() for cond in root_conditions],
    }
    spec = ExecutionSpec(
        schema_version="v1",
        spec_id=spec_id,
        mode="review_only",
        origin=origin,
        tasks=(task,),
        materials=req.materials,
        limits=req.limits,
        completion_conditions=root_conditions,
        spec_digest=canonical_digest(digest_basis),
    )
    validate_execution_spec(spec)
    return spec
