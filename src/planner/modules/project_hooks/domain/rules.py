"""Pure project-level hook rules: ``plan_guard``, ``review_gate``, ``session_context``, ``run_report``.

Host-level shell/git/safe-dir hook rules stay exclusively in Rust (``orch-policy`` via
``planner.modules.policy.domain.orch_bridge.evaluate_hook_via_orch``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from planner.kernel.path_globs import bare, globs_overlap
from planner.modules.execution.public import (
    TERMINAL_TASK_STATUSES,
    BudgetAccount,
    DecisionRequest,
    PlanAcceptanceRecord,
    ReviewRecord,
    Run,
    RunKind,
    RunTask,
    TaskStatus,
    verify_review_tree_freshness,
)
from planner.modules.policy.domain.orch_bridge import evaluate_hook_via_orch

__all__ = [
    "MAX_SESSION_CONTEXT_BYTES",
    "HookMode",
    "HookSurface",
    "HookVerdict",
    "ProjectHookDecision",
    "RunReport",
    "build_run_report",
    "build_session_context",
    "evaluate_host_hook",
    "evaluate_plan_guard",
    "evaluate_review_gate",
]

MAX_SESSION_CONTEXT_BYTES: Final = 2048
_RESERVED_PATTERNS: Final = (".planner/**", ".skm/**")


class HookMode(StrEnum):
    OFF = "off"
    WARN = "warn"
    STRICT = "strict"


class HookSurface(StrEnum):
    PLAN_GUARD = "plan_guard"
    REVIEW_GATE = "review_gate"
    SESSION_CONTEXT = "session_context"
    RUN_REPORT = "run_report"


class HookVerdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    CONTEXT = "context"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class ProjectHookDecision:
    verdict: HookVerdict
    surface: HookSurface
    reason_code: str | None = None
    message: str | None = None
    additional_context: str | None = None


@dataclass(frozen=True, slots=True)
class RunReport:
    """Structured project run report (never contains secrets or raw credentials)."""

    run_id: str
    kind: str
    status: str
    spec_id: str
    spec_digest: str
    task_counts: Mapping[str, int]
    accepted_tasks: int
    total_tasks: int
    review_count: int
    green_reviews: int
    open_blockers: int
    open_inbox_requests: int
    plan_accepted: bool | None
    budget_used_tokens: int | None
    budget_max_tokens: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "status": self.status,
            "spec_id": self.spec_id,
            "spec_digest": self.spec_digest,
            "task_counts": dict(self.task_counts),
            "accepted_tasks": self.accepted_tasks,
            "total_tasks": self.total_tasks,
            "review_count": self.review_count,
            "green_reviews": self.green_reviews,
            "open_blockers": self.open_blockers,
            "open_inbox_requests": self.open_inbox_requests,
            "plan_accepted": self.plan_accepted,
            "budget_used_tokens": self.budget_used_tokens,
            "budget_max_tokens": self.budget_max_tokens,
        }


def _emit_decision(
    surface: HookSurface,
    mode: HookMode,
    reason_code: str,
    message: str,
    *,
    force_strict: bool = False,
) -> ProjectHookDecision:
    if mode is HookMode.OFF:
        return ProjectHookDecision(HookVerdict.NONE, surface)
    if mode is HookMode.WARN and not force_strict:
        return ProjectHookDecision(
            HookVerdict.CONTEXT,
            surface,
            reason_code=reason_code,
            message=message,
            additional_context=message,
        )
    return ProjectHookDecision(HookVerdict.DENY, surface, reason_code=reason_code, message=message)


def evaluate_plan_guard(
    *,
    mode: HookMode,
    target_paths: Sequence[str],
    active_runs: Sequence[Run],
    active_tasks_by_run: Mapping[str, Sequence[RunTask]],
    caller_run_id: str | None = None,
    managed_paths: Sequence[str] = (),
) -> ProjectHookDecision:
    """Block edits to reserved/managed planner files or mutations bypassing active mandatory plan stages."""
    if mode is HookMode.OFF:
        return ProjectHookDecision(HookVerdict.NONE, HookSurface.PLAN_GUARD)

    managed_set = {bare(p) for p in managed_paths}
    for raw_path in target_paths:
        path = bare(raw_path)
        if path in managed_set or any(globs_overlap(path, pat) for pat in _RESERVED_PATTERNS):
            return _emit_decision(
                HookSurface.PLAN_GUARD,
                mode,
                "MANAGED_FILE",
                f"Direct edit to managed planner path {raw_path!r} is blocked by plan_guard.",
                force_strict=True,
            )

    for run in active_runs:
        if run.kind is not RunKind.PLAN:
            continue
        if caller_run_id is not None and str(run.id) == caller_run_id:
            continue
        tasks = active_tasks_by_run.get(str(run.id), ())
        for task in tasks:
            if task.status in TERMINAL_TASK_STATUSES:
                continue
            if task.declared_write_scope is None:
                if task.work_kind not in {"research", "review"} and target_paths:
                    return _emit_decision(
                        HookSurface.PLAN_GUARD,
                        mode,
                        "PLAN_STAGE_BYPASS",
                        f"Active planned task {task.display_key} has an exclusive undeclared write scope.",
                    )
                continue
            if not task.declared_write_scope:
                continue
            for raw_path in target_paths:
                path = bare(raw_path)
                if any(globs_overlap(path, rule["pattern"]) for rule in task.declared_write_scope):
                    return _emit_decision(
                        HookSurface.PLAN_GUARD,
                        mode,
                        "PLAN_STAGE_BYPASS",
                        f"Path {raw_path!r} belongs to unfinished mandatory plan task {task.display_key}.",
                    )

    return ProjectHookDecision(HookVerdict.ALLOW, HookSurface.PLAN_GUARD)


def evaluate_review_gate(
    *,
    mode: HookMode,
    reviews: Sequence[ReviewRecord],
    current_tree_digest: str,
    review_required: bool = True,
    expected_profile: str | None = None,
    expected_tree_digest: str | None = None,
) -> ProjectHookDecision:
    """Require a fresh green review matching target tree digest, profile, and zero open blockers."""
    if mode is HookMode.OFF or not review_required:
        return ProjectHookDecision(HookVerdict.ALLOW, HookSurface.REVIEW_GATE)
    if expected_tree_digest is not None and current_tree_digest != expected_tree_digest:
        return _emit_decision(
            HookSurface.REVIEW_GATE,
            mode,
            "REVIEW_RECEIPT_STALE",
            "Current tree digest does not match the review request target tree digest.",
        )
    if any(
        verify_review_tree_freshness(
            rec,
            current_tree_digest=current_tree_digest,
            expected_profile=expected_profile,
        )
        for rec in reviews
    ):
        return ProjectHookDecision(HookVerdict.ALLOW, HookSurface.REVIEW_GATE)
    return _emit_decision(
        HookSurface.REVIEW_GATE,
        mode,
        "REVIEW_RECEIPT_STALE",
        "Review receipt is missing, stale for current tree digest, wrong profile, or has open blockers.",
    )


def build_session_context(
    *,
    project_slug: str,
    active_runs: Sequence[Run],
    open_tasks: Sequence[RunTask],
    open_decisions: Sequence[DecisionRequest],
) -> ProjectHookDecision:
    """Produce a bounded, secret-free session context briefing for agent session start."""
    lines = [f"Project: {project_slug}", f"Active runs: {len(active_runs)}"]
    lines.extend(
        f"- Run {run.id} ({run.kind.value}, {run.status.value}, spec={run.spec_id})"
        for run in active_runs[:5]
    )
    if open_tasks:
        lines.append(f"Open tasks: {len(open_tasks)}")
        lines.extend(
            f"  * {task.display_key} [{task.status.value}] profile={task.profile}" for task in open_tasks[:8]
        )
    if open_decisions:
        lines.append(f"Pending inbox decisions: {len(open_decisions)}")
        lines.extend(
            f"  ? decision={req.id} task={req.task_id} status={req.status.value} options={len(req.options)}"
            for req in open_decisions[:5]
        )
    text = "\n".join(lines).encode("utf-8")[:MAX_SESSION_CONTEXT_BYTES].decode("utf-8", errors="ignore")
    return ProjectHookDecision(
        verdict=HookVerdict.CONTEXT,
        surface=HookSurface.SESSION_CONTEXT,
        additional_context=text,
        message=text,
    )


def build_run_report(
    *,
    run: Run,
    tasks: Sequence[RunTask],
    reviews: Sequence[ReviewRecord],
    open_decisions: Sequence[DecisionRequest],
    acceptance: PlanAcceptanceRecord | None = None,
    budget: BudgetAccount | None = None,
) -> RunReport:
    """Build a structured, secret-free run report."""
    counts: dict[str, int] = {}
    for task in tasks:
        counts[task.status.value] = counts.get(task.status.value, 0) + 1
    green = sum(1 for rec in reviews if rec.verdict.value == "green" and rec.open_blockers == 0)
    blockers = sum(rec.open_blockers for rec in reviews)
    return RunReport(
        run_id=str(run.id),
        kind=run.kind.value,
        status=run.status.value,
        spec_id=run.spec_id,
        spec_digest=run.spec_digest,
        task_counts=counts,
        accepted_tasks=counts.get(TaskStatus.ACCEPTED.value, 0),
        total_tasks=len(tasks),
        review_count=len(reviews),
        green_reviews=green,
        open_blockers=blockers,
        open_inbox_requests=len(open_decisions),
        plan_accepted=None if acceptance is None else acceptance.accepted,
        budget_used_tokens=None if budget is None else budget.used_tokens,
        budget_max_tokens=None if budget is None else budget.max_tokens,
    )


def evaluate_host_hook(
    *,
    event: Mapping[str, Any],
    surface: str,
    mode: HookMode,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Delegate host-level hook rules strictly to ``orch_native.evaluate_host_policy(kind='hook')``."""
    return evaluate_hook_via_orch(event=event, surface=surface, mode=mode.value, context=context)
