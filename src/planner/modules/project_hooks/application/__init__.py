"""Application services for evaluating project hooks against live UoW execution state."""

from __future__ import annotations

from collections.abc import Sequence

from planner.kernel.ids import ProjectId, RunId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.public import (
    TERMINAL_TASK_STATUSES,
    BudgetRepository,
    DecisionRequest,
    InboxRepository,
    PlanAcceptanceRepository,
    ReviewRepository,
    RunRepository,
    RunTask,
    RunTaskRepository,
)
from planner.modules.project_hooks.domain.rules import (
    HookMode,
    ProjectHookDecision,
    RunReport,
    build_run_report,
    build_session_context,
    evaluate_plan_guard,
    evaluate_review_gate,
)

__all__ = [
    "check_plan_guard",
    "check_review_gate",
    "generate_run_report",
    "render_session_context",
]


def check_plan_guard(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    target_paths: Sequence[str],
    mode: HookMode = HookMode.STRICT,
    caller_run_id: RunId | None = None,
    managed_paths: Sequence[str] = (),
) -> ProjectHookDecision:
    runs = uow.repo(RunRepository).list_active_for_project(project_id)
    task_repo = uow.repo(RunTaskRepository)
    tasks_by_run = {str(run.id): task_repo.list_for_run(run.id) for run in runs}
    return evaluate_plan_guard(
        mode=mode,
        target_paths=target_paths,
        active_runs=runs,
        active_tasks_by_run=tasks_by_run,
        caller_run_id=None if caller_run_id is None else str(caller_run_id),
        managed_paths=managed_paths,
    )


def check_review_gate(
    uow: UnitOfWork,
    *,
    run_id: RunId,
    current_tree_digest: str,
    mode: HookMode = HookMode.STRICT,
    review_required: bool = True,
    expected_profile: str | None = None,
) -> ProjectHookDecision:
    review_repo = uow.repo(ReviewRepository)
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    valid_task_ids = {t.id for t in tasks}
    reviews = tuple(
        rec
        for rec in review_repo.list_for_run(run_id)
        if rec.run_id == run_id and rec.task_id in valid_task_ids
    )
    review_req = review_repo.get_request_by_run(run_id)
    expected_tree_digest: str | None = None
    resolved_profile = expected_profile
    if review_req is not None:
        expected_tree_digest = review_req.tree_digest
        if resolved_profile is None:
            resolved_profile = review_req.profile
    elif resolved_profile is None:
        required_profiles = {
            t.review_profile for t in tasks if t.review_mode == "required" and t.review_profile
        }
        if len(required_profiles) == 1:
            resolved_profile = next(iter(required_profiles))

    return evaluate_review_gate(
        mode=mode,
        reviews=reviews,
        current_tree_digest=current_tree_digest,
        review_required=review_required,
        expected_profile=resolved_profile,
        expected_tree_digest=expected_tree_digest,
    )


def render_session_context(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    project_slug: str,
) -> ProjectHookDecision:
    runs = uow.repo(RunRepository).list_active_for_project(project_id)
    task_repo = uow.repo(RunTaskRepository)
    inbox_repo = uow.repo(InboxRepository)
    open_tasks: list[RunTask] = []
    open_decisions: list[DecisionRequest] = []
    for run in runs:
        open_tasks.extend(t for t in task_repo.list_for_run(run.id) if t.status not in TERMINAL_TASK_STATUSES)
        open_decisions.extend(inbox_repo.list_open_for_run(run.id))
    return build_session_context(
        project_slug=project_slug,
        active_runs=runs,
        open_tasks=open_tasks,
        open_decisions=open_decisions,
    )


def generate_run_report(uow: UnitOfWork, *, run_id: RunId) -> RunReport:
    run = uow.repo(RunRepository).get(run_id)
    tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
    reviews = uow.repo(ReviewRepository).list_for_run(run_id)
    open_decisions = uow.repo(InboxRepository).list_open_for_run(run_id)
    acceptance = uow.repo(PlanAcceptanceRepository).latest_for_run(run_id)
    budget = uow.repo(BudgetRepository).get_for_run(run_id)
    return build_run_report(
        run=run,
        tasks=tasks,
        reviews=reviews,
        open_decisions=open_decisions,
        acceptance=acceptance,
        budget=budget,
    )
