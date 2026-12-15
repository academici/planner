"""Run lifecycle commands: planned runs, clean ad-hoc runs, standalone reviews, pause/resume/cancel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, PreconditionFailed, ValidationFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import (
    EntityId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkspaceId,
)
from planner.kernel.path_globs import globs_overlap
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.domain.events import RunStarted
from planner.modules.execution.domain.governance import ReviewRequestRecord
from planner.modules.execution.domain.models import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    TERMINAL_TASK_STATUSES,
    EdgeKind,
    ExecutionBundle,
    ResourcePin,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    RunTaskEdge,
    TaskKind,
    TaskStatus,
    canonical_digest,
    default_workflow_for_run_kind,
)
from planner.modules.execution.domain.specs import (
    AdhocRequestInput,
    ReviewRequestInput,
    build_adhoc_execution_spec,
    build_review_execution_spec,
    compute_task_digest,
)
from planner.modules.execution.ports import (
    ExecutionBundleRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.planning.public import (
    ExecutionSpec,
    ExecutionTaskSpec,
    validate_execution_spec,
)

__all__ = [
    "cancel_run",
    "pause_run",
    "request_review",
    "resume_run",
    "run_adhoc",
    "start_planned_run",
]


def _parse_scope_entries(patterns: Sequence[str]) -> tuple[dict[str, str], ...]:
    entries: list[dict[str, str]] = []
    for raw in patterns:
        if ":" in raw and not raw.startswith(":"):
            mount, pattern = raw.split(":", 1)
            entries.append({"mount": mount, "pattern": pattern})
        else:
            entries.append({"mount": "repo", "pattern": raw})
    return tuple(entries)


def _scopes_intersect_plan(
    adhoc_scope: Sequence[Mapping[str, str]],
    plan_scope: Sequence[Mapping[str, str]] | None,
) -> bool:
    if plan_scope is None:
        return True
    if not plan_scope:
        return False
    if not adhoc_scope:
        return True
    for left in adhoc_scope:
        for right in plan_scope:
            if left["mount"] == right["mount"] and globs_overlap(left["pattern"], right["pattern"]):
                return True
    return False


def _enforce_no_plan_stage_bypass(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    req: AdhocRequestInput,
) -> None:
    """Prevent ad-hoc runs from bypassing mandatory unfinished stages of active planned runs."""
    active_runs = uow.repo(RunRepository).list_active_for_project(project_id)
    planned_runs = [run for run in active_runs if run.kind is RunKind.PLAN]
    if not planned_runs:
        return

    task_repo = uow.repo(RunTaskRepository)
    adhoc_scope = _parse_scope_entries(req.write_scope)
    is_read_only = req.work_kind in {"research", "review"} and not adhoc_scope

    for run in planned_runs:
        for task in task_repo.list_for_run(run.id):
            if task.status in TERMINAL_TASK_STATUSES:
                continue
            if req.task_key == task.display_key:
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    f"ad-hoc run cannot bypass mandatory planned task {task.display_key}",
                    details={
                        "reason": "plan_stage_bypass",
                        "plan_run_id": str(run.id),
                        "task_key": task.display_key,
                    },
                )
            if not is_read_only and _scopes_intersect_plan(adhoc_scope, task.declared_write_scope):
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    f"ad-hoc write scope overlaps unfinished mandatory planned task {task.display_key}",
                    details={
                        "reason": "plan_stage_bypass",
                        "plan_run_id": str(run.id),
                        "task_key": task.display_key,
                    },
                )


def _task_kind_from_spec(task: ExecutionTaskSpec, *, run_kind: RunKind) -> TaskKind:
    if run_kind in {RunKind.ADHOC, RunKind.REVIEW_REQUEST}:
        return TaskKind.ADHOC
    if task.task_key.startswith("IG-") or task.task_key.endswith(":gate"):
        return TaskKind.ITEM_GATE
    if task.task_key.startswith("PG-"):
        return TaskKind.PHASE_GATE
    return TaskKind.UNIT


def _build_tasks_and_edges(
    *,
    run: Run,
    spec: ExecutionSpec,
    ids: IdGenerator,
    now: datetime,
    entity_bindings: Mapping[str, tuple[EntityId, str]] = {},
    work_kind_default: str = "code",
) -> tuple[tuple[RunTask, ...], tuple[RunTaskEdge, ...]]:
    task_id_by_key = {task_spec.task_key: TaskId(ids.new_id()) for task_spec in spec.tasks}

    tasks: list[RunTask] = []
    edges: list[RunTaskEdge] = []
    for position, task_spec in enumerate(spec.tasks, start=1):
        tid = task_id_by_key[task_spec.task_key]
        binding = entity_bindings.get(task_spec.task_key)
        entity_id = None if binding is None else binding[0]
        entity_kind = None if binding is None else binding[1]
        scope_entries = _parse_scope_entries(task_spec.write_scope)
        declared_scope: tuple[Mapping[str, str], ...] | None = (
            () if run.kind is RunKind.REVIEW_REQUEST else (scope_entries if task_spec.write_scope else ())
        )
        t_digest = compute_task_digest(
            task_key=task_spec.task_key,
            profile=task_spec.profile,
            instruction_text=task_spec.instruction_text or "",
            write_scope=task_spec.write_scope,
            checks=task_spec.checks,
            review_required=task_spec.review_required,
        )
        tasks.append(
            RunTask(
                id=tid,
                run_id=run.id,
                workspace_id=run.workspace_id,
                plan_id=run.plan_id,
                revision_id=run.revision_id,
                spec_entity_id=entity_id,
                spec_entity_kind=entity_kind,
                display_key=task_spec.task_key,
                position=position,
                kind=_task_kind_from_spec(task_spec, run_kind=run.kind),
                status=TaskStatus.READY,
                work_kind="review" if run.kind is RunKind.REVIEW_REQUEST else work_kind_default,
                profile=task_spec.profile,
                review_mode="required" if task_spec.review_required else "waived",
                review_profile=task_spec.profile if task_spec.review_required else None,
                declared_write_scope=declared_scope,
                checks=task_spec.checks,
                task_digest=t_digest,
                last_activity_at=now,
            )
        )
        for prereq_key in task_spec.depends_on:
            prereq_id = task_id_by_key.get(prereq_key)
            if prereq_id is None:
                raise ValidationFailed(
                    ErrorCode.INVALID_REFERENCE,
                    f"task {task_spec.task_key} depends on unknown task {prereq_key}",
                )
            edges.append(
                RunTaskEdge(
                    run_id=run.id,
                    dependent_task_id=tid,
                    prerequisite_task_id=prereq_id,
                    kind=EdgeKind.BLOCKS,
                )
            )
    return tuple(tasks), tuple(edges)


def start_planned_run(  # noqa: PLR0913 - explicit planned run inputs
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    scope_id: ScopeId,
    plan_id: PlanId,
    revision_id: RevisionId,
    spec: ExecutionSpec,
    created_by: PrincipalId,
    ids: IdGenerator,
    now: datetime,
    config_snapshot: Mapping[str, Any] = {},
    policy_digest: str | None = None,
    resource_pins: tuple[ResourcePin, ...] = (),
    entity_bindings: Mapping[str, tuple[EntityId, str]] = {},
    workflow_definition: Mapping[str, Any] | None = None,
    max_units: int = 2,
    deadline_at: datetime | None = None,
) -> tuple[Run, ExecutionBundle, tuple[RunTask, ...]]:
    """Start a planned run strictly from a compiled ``ExecutionSpec(mode='plan_compiled')``."""
    validate_execution_spec(spec)
    if spec.mode != "plan_compiled" or spec.origin.source != "planner_revision":
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "start_planned_run requires a plan_compiled ExecutionSpec from planner_revision",
        )
    if spec.origin.ref_id != str(revision_id):
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            "compiled ExecutionSpec origin.ref_id does not match revision_id",
            details={"origin_ref_id": spec.origin.ref_id, "revision_id": str(revision_id)},
        )
    run_id = RunId(ids.new_id())
    wf = (
        dict(workflow_definition)
        if workflow_definition is not None
        else default_workflow_for_run_kind(
            RunKind.PLAN, review_required=any(t.review_required for t in spec.tasks)
        )
    )
    bundle = ExecutionBundle.from_spec(
        run_id=run_id,
        spec=spec,
        workflow_definition=wf,
        config_snapshot=config_snapshot,
        policy_digest=policy_digest or canonical_digest({"policy": "default"}),
        resource_pins=resource_pins,
        created_at=now,
    )
    run = Run(
        id=run_id,
        workspace_id=workspace_id,
        project_id=project_id,
        scope_id=scope_id,
        kind=RunKind.PLAN,
        status=RunStatus.RUNNING,
        plan_id=plan_id,
        revision_id=revision_id,
        spec_id=spec.spec_id,
        spec_digest=spec.spec_digest,
        created_by=created_by,
        created_at=now,
        updated_at=now,
        max_units=max_units,
        deadline_at=deadline_at,
    )
    tasks, edges = _build_tasks_and_edges(
        run=run, spec=spec, ids=ids, now=now, entity_bindings=entity_bindings
    )
    uow.repo(RunRepository).add(run)
    uow.repo(ExecutionBundleRepository).add(bundle)
    uow.repo(RunTaskRepository).add_many(tasks, edges)
    uow.record(
        RunStarted(run_id=run.id, workspace_id=workspace_id, kind=run.kind.value, spec_digest=run.spec_digest)
    )
    return run, bundle, tasks


def run_adhoc(  # noqa: PLR0913 - explicit ad-hoc run inputs
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    scope_id: ScopeId,
    request: AdhocRequestInput,
    created_by: PrincipalId,
    ids: IdGenerator,
    now: datetime,
    config_snapshot: Mapping[str, Any] = {},
    policy_digest: str | None = None,
    resource_pins: tuple[ResourcePin, ...] = (),
    deadline_at: datetime | None = None,
) -> tuple[Run, ExecutionBundle, tuple[RunTask, ...]]:
    """Start a clean ad-hoc run on project scope via ``ExecutionSpec(mode='ad_hoc')`` without quick-fix."""
    _enforce_no_plan_stage_bypass(uow, project_id=project_id, req=request)
    spec = build_adhoc_execution_spec(request)
    run_id = RunId(ids.new_id())
    wf = default_workflow_for_run_kind(RunKind.ADHOC)
    bundle = ExecutionBundle.from_spec(
        run_id=run_id,
        spec=spec,
        workflow_definition=wf,
        config_snapshot=config_snapshot,
        policy_digest=policy_digest or canonical_digest({"policy": "default"}),
        resource_pins=resource_pins,
        created_at=now,
    )
    run = Run(
        id=run_id,
        workspace_id=workspace_id,
        project_id=project_id,
        scope_id=scope_id,
        kind=RunKind.ADHOC,
        status=RunStatus.RUNNING,
        plan_id=None,
        revision_id=None,
        spec_id=spec.spec_id,
        spec_digest=spec.spec_digest,
        created_by=created_by,
        created_at=now,
        updated_at=now,
        max_units=1,
        deadline_at=deadline_at,
    )
    tasks, edges = _build_tasks_and_edges(
        run=run, spec=spec, ids=ids, now=now, work_kind_default=request.work_kind
    )
    uow.repo(RunRepository).add(run)
    uow.repo(ExecutionBundleRepository).add(bundle)
    uow.repo(RunTaskRepository).add_many(tasks, edges)
    uow.record(
        RunStarted(run_id=run.id, workspace_id=workspace_id, kind=run.kind.value, spec_digest=run.spec_digest)
    )
    return run, bundle, tasks


def request_review(  # noqa: PLR0913 - explicit standalone review inputs
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    scope_id: ScopeId,
    request: ReviewRequestInput,
    created_by: PrincipalId,
    ids: IdGenerator,
    now: datetime,
    config_snapshot: Mapping[str, Any] = {},
    policy_digest: str | None = None,
    resource_pins: tuple[ResourcePin, ...] = (),
    deadline_at: datetime | None = None,
) -> tuple[Run, ExecutionBundle, ReviewRequestRecord, tuple[RunTask, ...]]:
    """Start a standalone review via ``ExecutionSpec(mode='review_only')`` without dummy revision or P1.1."""
    req_digest = canonical_digest(
        {
            "title": request.title,
            "repository": request.target.repository,
            "tree_digest": request.target.tree_digest,
            "base_ref": request.target.base_ref,
            "head_ref": request.target.head_ref,
            "working_tree": request.target.working_tree,
            "profile": request.profile,
            "focus_instructions": request.focus_instructions,
        }
    )
    run_repo = uow.repo(RunRepository)
    if request.idempotency_key is not None:
        existing = run_repo.find_by_idempotency(project_id, request.idempotency_key)
        if existing is not None:
            if existing.request_digest != req_digest:
                raise Conflict(
                    ErrorCode.IDEMPOTENCY_KEY_REUSED,
                    "review idempotency_key reused with different request payload",
                    details={"idempotency_key": request.idempotency_key},
                )
            existing_bundle = uow.repo(ExecutionBundleRepository).get(existing.id)
            existing_review_req = uow.repo(ReviewRepository).get_request_by_run(existing.id)
            if existing_review_req is None:
                raise PreconditionFailed(
                    ErrorCode.INVALID_TRANSITION, "idempotent run is not a review request"
                )
            existing_tasks = uow.repo(RunTaskRepository).list_for_run(existing.id)
            return existing, existing_bundle, existing_review_req, existing_tasks

    spec = build_review_execution_spec(request)
    run_id = RunId(ids.new_id())
    wf = default_workflow_for_run_kind(RunKind.REVIEW_REQUEST)
    bundle = ExecutionBundle.from_spec(
        run_id=run_id,
        spec=spec,
        workflow_definition=wf,
        config_snapshot=config_snapshot,
        policy_digest=policy_digest or canonical_digest({"policy": "default"}),
        resource_pins=resource_pins,
        created_at=now,
    )
    run = Run(
        id=run_id,
        workspace_id=workspace_id,
        project_id=project_id,
        scope_id=scope_id,
        kind=RunKind.REVIEW_REQUEST,
        status=RunStatus.RUNNING,
        plan_id=None,
        revision_id=None,
        spec_id=spec.spec_id,
        spec_digest=spec.spec_digest,
        created_by=created_by,
        created_at=now,
        updated_at=now,
        max_units=1,
        deadline_at=deadline_at,
        idempotency_key=request.idempotency_key,
        request_digest=req_digest,
    )
    review_record = ReviewRequestRecord(
        id=ids.new_id(),
        workspace_id=workspace_id,
        project_id=project_id,
        run_id=run_id,
        plan_id=None,
        revision_id=None,
        repository=request.target.repository,
        tree_digest=request.target.tree_digest,
        base_ref=request.target.base_ref,
        head_ref=request.target.head_ref,
        working_tree=request.target.working_tree,
        profile=request.profile,
        idempotency_key=request.idempotency_key,
        request_digest=req_digest,
        created_at=now,
    )
    tasks, edges = _build_tasks_and_edges(run=run, spec=spec, ids=ids, now=now, work_kind_default="review")
    run_repo.add(run)
    uow.repo(ExecutionBundleRepository).add(bundle)
    uow.repo(ReviewRepository).add_request(review_record)
    uow.repo(RunTaskRepository).add_many(tasks, edges)
    uow.record(
        RunStarted(run_id=run.id, workspace_id=workspace_id, kind=run.kind.value, spec_digest=run.spec_digest)
    )
    return run, bundle, review_record, tasks


def pause_run(uow: UnitOfWork, *, run_id: RunId, now: datetime) -> Run:
    repo = uow.repo(RunRepository)
    run = repo.get(run_id)
    if run.status not in ACTIVE_RUN_STATUSES:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            f"cannot pause run in status {run.status.value}",
            details={"run_id": str(run_id), "status": run.status.value},
        )
    updated = replace(run, status=RunStatus.PAUSED, updated_at=now, row_version=run.row_version + 1)
    repo.save(updated, expected_version=run.row_version)
    return updated


def resume_run(uow: UnitOfWork, *, run_id: RunId, now: datetime) -> Run:
    repo = uow.repo(RunRepository)
    run = repo.get(run_id)
    if run.emergency_stopped:
        raise PreconditionFailed(
            ErrorCode.EMERGENCY_STOPPED,
            "cannot resume an emergency-stopped run",
            details={"run_id": str(run_id)},
        )
    if run.status is not RunStatus.PAUSED:
        raise PreconditionFailed(
            ErrorCode.INVALID_TRANSITION,
            f"cannot resume run in status {run.status.value}",
            details={"run_id": str(run_id), "status": run.status.value},
        )
    updated = replace(run, status=RunStatus.RUNNING, updated_at=now, row_version=run.row_version + 1)
    repo.save(updated, expected_version=run.row_version)
    return updated


def cancel_run(uow: UnitOfWork, *, run_id: RunId, now: datetime, emergency: bool = False) -> Run:
    repo = uow.repo(RunRepository)
    run = repo.get(run_id)
    if run.status in TERMINAL_RUN_STATUSES:
        raise PreconditionFailed(
            ErrorCode.RUN_NOT_ACTIVE,
            f"run is already terminal ({run.status.value})",
            details={"run_id": str(run_id), "status": run.status.value},
        )
    updated = replace(
        run,
        status=RunStatus.CANCELLED,
        emergency_stopped=run.emergency_stopped or emergency,
        updated_at=now,
        row_version=run.row_version + 1,
    )
    repo.save(updated, expected_version=run.row_version)
    return updated
