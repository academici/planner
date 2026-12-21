"""Run lifecycle commands: planned runs, clean ad-hoc runs, standalone reviews, pause/resume/cancel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    PreconditionFailed,
    ValidationFailed,
)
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
from planner.kernel.path_globs import bare, globs_overlap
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
    ENTITY_ID_PREFIX,
    ExecutionSpec,
    ExecutionTaskSpec,
    compile_execution_graph,
    get_revision_meta,
    get_revision_specification,
    resolve_entity,
    validate_execution_spec,
)

__all__ = [
    "cancel_run",
    "enforce_adhoc_task_no_plan_bypass",
    "has_adhoc_plan_conflict",
    "pause_run",
    "request_review",
    "resume_run",
    "run_adhoc",
    "start_planned_run",
]

_PLANNED_ENTITY_KIND_BY_TASK_KIND: Mapping[TaskKind, str] = {
    TaskKind.UNIT: "unit",
    TaskKind.ITEM: "item",
    TaskKind.ITEM_GATE: "item",
    TaskKind.PHASE_GATE: "phase",
}


def _normalize_task_key(raw: str) -> str:
    return raw.strip().casefold()


def _parse_scope_entries(patterns: Sequence[str]) -> tuple[dict[str, str], ...]:
    entries: list[dict[str, str]] = []
    for raw in patterns:
        cleaned = raw.strip()
        if not cleaned:
            continue
        if ":" in cleaned and not cleaned.startswith(":"):
            mount, pattern = cleaned.split(":", 1)
            entries.append({"mount": mount.strip(), "pattern": bare(pattern.strip())})
        else:
            entries.append({"mount": "repo", "pattern": bare(cleaned)})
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
            if left["mount"] == right["mount"] and globs_overlap(
                bare(left["pattern"]), bare(right["pattern"])
            ):
                return True
    return False


def _find_adhoc_plan_conflict(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    task_key: str,
    work_kind: str,
    adhoc_scope: Sequence[Mapping[str, str]],
) -> tuple[RunId, str, str] | None:
    """Return ``(plan_run_id, conflicting_task_key, detail_message)`` if ad-hoc work conflicts with a plan."""
    active_runs = uow.repo(RunRepository).list_active_for_project(project_id)
    planned_runs = [run for run in active_runs if run.kind is RunKind.PLAN]
    if not planned_runs:
        return None

    task_repo = uow.repo(RunTaskRepository)
    norm_key = _normalize_task_key(task_key)
    is_read_only = work_kind in {"research", "review"} and not adhoc_scope

    for run in planned_runs:
        for task in task_repo.list_for_run(run.id):
            if task.status in TERMINAL_TASK_STATUSES:
                continue
            if norm_key == _normalize_task_key(task.display_key):
                return (
                    run.id,
                    task.display_key,
                    f"ad-hoc run cannot bypass mandatory planned task {task.display_key}",
                )
            if not is_read_only and _scopes_intersect_plan(adhoc_scope, task.declared_write_scope):
                return (
                    run.id,
                    task.display_key,
                    f"ad-hoc write scope overlaps unfinished mandatory planned task {task.display_key}",
                )
    return None


def has_adhoc_plan_conflict(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    task: RunTask,
) -> bool:
    """Return True if an existing ad-hoc task conflicts with any active planned run in ``project_id``."""
    scope = () if task.declared_write_scope is None else task.declared_write_scope
    return (
        _find_adhoc_plan_conflict(
            uow,
            project_id=project_id,
            task_key=task.display_key,
            work_kind=task.work_kind,
            adhoc_scope=scope,
        )
        is not None
    )


def enforce_adhoc_task_no_plan_bypass(
    uow: UnitOfWork,
    *,
    run: Run,
    task: RunTask,
) -> None:
    """Re-verify at dispatch/claim time that an ad-hoc task does not bypass any active planned run."""
    if run.kind is not RunKind.ADHOC:
        return
    scope = () if task.declared_write_scope is None else task.declared_write_scope
    conflict = _find_adhoc_plan_conflict(
        uow,
        project_id=run.project_id,
        task_key=task.display_key,
        work_kind=task.work_kind,
        adhoc_scope=scope,
    )
    if conflict is not None:
        plan_run_id, plan_task_key, message = conflict
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            message,
            details={
                "reason": "plan_stage_bypass",
                "plan_run_id": str(plan_run_id),
                "task_key": plan_task_key,
            },
        )


def _enforce_no_plan_stage_bypass(
    uow: UnitOfWork,
    *,
    project_id: ProjectId,
    req: AdhocRequestInput,
) -> None:
    """Prevent ad-hoc runs from bypassing mandatory unfinished stages of active planned runs."""
    adhoc_scope = _parse_scope_entries(req.write_scope)
    conflict = _find_adhoc_plan_conflict(
        uow,
        project_id=project_id,
        task_key=req.task_key,
        work_kind=req.work_kind,
        adhoc_scope=adhoc_scope,
    )
    if conflict is not None:
        plan_run_id, plan_task_key, message = conflict
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            message,
            details={
                "reason": "plan_stage_bypass",
                "plan_run_id": str(plan_run_id),
                "task_key": plan_task_key,
            },
        )


def _gate_base_key(task_key: str) -> str | None:
    for suffix in ("#gate", ":gate"):
        if task_key.endswith(suffix):
            return task_key[: -len(suffix)]
    return None


def _resolve_entity_binding(
    task_key: str,
    entity_bindings: Mapping[str, tuple[EntityId, str]],
) -> tuple[EntityId, str] | None:
    direct = entity_bindings.get(task_key)
    if direct is not None:
        return direct
    base = _gate_base_key(task_key)
    if base is not None:
        return entity_bindings.get(base)
    return None


def _task_kind_from_spec(
    task: ExecutionTaskSpec,
    *,
    run_kind: RunKind,
    entity_kind: str | None = None,
) -> TaskKind:
    if run_kind in {RunKind.ADHOC, RunKind.REVIEW_REQUEST}:
        return TaskKind.ADHOC
    steps = task.steps or ()
    has_agent_step = any(step.kind == "agent_step" for step in steps)
    has_gate_step = any(step.kind in {"acceptance_gate", "agent_review", "run_checks"} for step in steps)
    base_gate = _gate_base_key(task.task_key)
    is_gate = (
        base_gate is not None
        or task.task_key.startswith(("IG-", "PG-"))
        or (bool(steps) and not has_agent_step and has_gate_step)
    )
    if is_gate:
        if entity_kind == "phase" or task.task_key.startswith("PG-"):
            return TaskKind.PHASE_GATE
        if entity_kind == "item" or task.task_key.startswith("IG-"):
            return TaskKind.ITEM_GATE
        if base_gate is not None and "." in base_gate:
            return TaskKind.ITEM_GATE
        return TaskKind.PHASE_GATE
    if entity_kind == "item":
        return TaskKind.ITEM
    return TaskKind.UNIT


def _resolve_task_review_profile(task_spec: ExecutionTaskSpec) -> str | None:
    if not task_spec.review_required:
        return None
    for step in task_spec.steps or ():
        if step.kind == "agent_review" and step.profile:
            return step.profile
    return task_spec.profile


def _expected_entity_display_key(task_key: str) -> str:
    base = _gate_base_key(task_key)
    return base if base is not None else task_key


def _verify_revision_entity_members(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    plan_id: PlanId,
    revision_id: RevisionId,
    tasks: Sequence[RunTask],
) -> None:
    """Verify every planned task binds the exact revision member matching its key, UUID, and kind."""
    try:
        meta = get_revision_meta(uow, revision_id)
    except NotFound as exc:
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            f"plan revision {revision_id} not found",
            details={"plan_id": str(plan_id), "revision_id": str(revision_id)},
        ) from exc
    if meta.plan_id != plan_id or meta.workspace_id != workspace_id or meta.project_id != project_id:
        raise ValidationFailed(
            ErrorCode.INVALID_REFERENCE,
            "revision does not belong to plan/project/workspace",
            details={
                "plan_id": str(plan_id),
                "project_id": str(project_id),
                "revision_id": str(revision_id),
            },
        )
    for task in tasks:
        if task.spec_entity_id is None or task.spec_entity_kind is None:
            continue
        expected_key = _expected_entity_display_key(task.display_key)
        try:
            member = resolve_entity(uow, revision_id, f"{ENTITY_ID_PREFIX}{task.spec_entity_id}")
        except NotFound as exc:
            raise ValidationFailed(
                ErrorCode.INVALID_REFERENCE,
                f"task {task.display_key} entity {task.spec_entity_id} not in revision {revision_id}",
                details={
                    "task_key": task.display_key,
                    "spec_entity_id": str(task.spec_entity_id),
                    "spec_entity_kind": task.spec_entity_kind,
                    "revision_id": str(revision_id),
                },
            ) from exc
        if member.entity_kind.value != task.spec_entity_kind:
            raise ValidationFailed(
                ErrorCode.INVALID_REFERENCE,
                f"task {task.display_key} entity kind mismatch in revision {revision_id}",
                details={
                    "task_key": task.display_key,
                    "expected_entity_kind": task.spec_entity_kind,
                    "actual_entity_kind": member.entity_kind.value,
                    "revision_id": str(revision_id),
                },
            )
        if member.display_key != expected_key:
            raise ValidationFailed(
                ErrorCode.INVALID_REFERENCE,
                (
                    f"task {task.display_key} entity {task.spec_entity_id} belongs to "
                    f"{member.display_key!r}, expected {expected_key!r}"
                ),
                details={
                    "task_key": task.display_key,
                    "expected_display_key": expected_key,
                    "actual_display_key": member.display_key,
                    "spec_entity_id": str(task.spec_entity_id),
                    "revision_id": str(revision_id),
                },
            )
        try:
            by_key = resolve_entity(uow, revision_id, expected_key)
        except NotFound as exc:
            raise ValidationFailed(
                ErrorCode.INVALID_REFERENCE,
                f"task {task.display_key} expected entity key {expected_key!r} not in revision {revision_id}",
                details={
                    "task_key": task.display_key,
                    "expected_display_key": expected_key,
                    "revision_id": str(revision_id),
                },
            ) from exc
        if by_key.entity_id != task.spec_entity_id or by_key.entity_kind.value != task.spec_entity_kind:
            raise ValidationFailed(
                ErrorCode.INVALID_REFERENCE,
                f"task {task.display_key} entity binding does not match member {expected_key!r}",
                details={
                    "task_key": task.display_key,
                    "expected_entity_id": str(by_key.entity_id),
                    "actual_entity_id": str(task.spec_entity_id),
                    "revision_id": str(revision_id),
                },
            )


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
    bound_key_by_entity: dict[EntityId, str] = {}
    for position, task_spec in enumerate(spec.tasks, start=1):
        tid = task_id_by_key[task_spec.task_key]
        binding = _resolve_entity_binding(task_spec.task_key, entity_bindings)
        entity_id = None if binding is None else binding[0]
        entity_kind = None if binding is None else binding[1]
        kind = _task_kind_from_spec(task_spec, run_kind=run.kind, entity_kind=entity_kind)

        if run.kind is RunKind.PLAN and kind in _PLANNED_ENTITY_KIND_BY_TASK_KIND:
            expected_kind = _PLANNED_ENTITY_KIND_BY_TASK_KIND[kind]
            if entity_id is None or entity_kind is None:
                raise ValidationFailed(
                    ErrorCode.INVALID_REFERENCE,
                    f"planned task {task_spec.task_key} ({kind.value}) requires an entity binding",
                    details={"task_key": task_spec.task_key, "task_kind": kind.value},
                )
            if entity_kind != expected_kind:
                raise ValidationFailed(
                    ErrorCode.INVALID_REFERENCE,
                    f"planned task {task_spec.task_key} expects {expected_kind!r}, got {entity_kind!r}",
                    details={
                        "task_key": task_spec.task_key,
                        "expected_entity_kind": expected_kind,
                        "actual_entity_kind": entity_kind,
                    },
                )
            expected_key = _expected_entity_display_key(task_spec.task_key)
            prev_key = bound_key_by_entity.get(entity_id)
            if prev_key is not None and prev_key != expected_key:
                raise ValidationFailed(
                    ErrorCode.INVALID_REFERENCE,
                    (
                        f"entity {entity_id} cannot be bound to distinct planned keys "
                        f"{prev_key!r} and {expected_key!r}"
                    ),
                    details={
                        "task_key": task_spec.task_key,
                        "spec_entity_id": str(entity_id),
                        "first_key": prev_key,
                        "second_key": expected_key,
                    },
                )
            bound_key_by_entity[entity_id] = expected_key
        elif run.kind in {RunKind.ADHOC, RunKind.REVIEW_REQUEST}:
            entity_id = None
            entity_kind = None

        declared_scope: tuple[Mapping[str, str], ...] | None = _parse_scope_entries(task_spec.write_scope)
        if run.kind is RunKind.REVIEW_REQUEST or kind in {TaskKind.ITEM_GATE, TaskKind.PHASE_GATE}:
            declared_scope = ()
        elif run.kind is RunKind.PLAN and not declared_scope:
            # Unknown footprints conflict conservatively, unlike explicitly read-only gates.
            declared_scope = None
        t_digest = compute_task_digest(
            task_key=task_spec.task_key,
            profile=task_spec.profile,
            instruction_text=task_spec.instruction_text or "",
            write_scope=task_spec.write_scope,
            checks=task_spec.checks,
            review_required=task_spec.review_required,
        )
        review_profile = _resolve_task_review_profile(task_spec)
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
                kind=kind,
                status=TaskStatus.READY,
                work_kind="review" if run.kind is RunKind.REVIEW_REQUEST else work_kind_default,
                profile=task_spec.profile,
                review_mode="required" if task_spec.review_required else "waived",
                review_profile=review_profile,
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
    run_id: RunId | None = None,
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
    resolved_run_id = run_id if run_id is not None else RunId(ids.new_id())
    run = Run(
        id=resolved_run_id,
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
    _verify_revision_entity_members(
        uow,
        workspace_id=workspace_id,
        project_id=project_id,
        plan_id=plan_id,
        revision_id=revision_id,
        tasks=tasks,
    )
    # A caller other than the HTTP entrypoint must not be able to drop a required gate.
    revision = get_revision_specification(uow, revision_id)
    graph = compile_execution_graph(revision, revision_id)
    # Preserve the revision's read-only work kinds for the scheduler and the worker.
    kinds = {item.key: item.work_kind.value for item in revision.items}
    for unit in revision.units:
        kinds[unit.key] = unit.work_kind.value if unit.work_kind else kinds[unit.key.split("/")[0]]
    tasks = tuple(replace(t, work_kind=kinds.get(t.display_key, t.work_kind)) for t in tasks)
    selected = {t.display_key: t for t in tasks}
    contracts = {t.task_key: t for t in spec.tasks}
    for node in graph.tasks:
        if node.task_key not in selected:
            continue
        contract = contracts[node.task_key]
        required = {
            (f"criterion:{c.verification_mode.value}:{c.id}", c.key)
            for c in revision.criteria_of(node.task_key.removesuffix("#gate"))
        }
        actual = {(c.condition_id, c.target) for c in contract.completion_conditions or () if c.required}
        if not required.issubset(actual) or not {binding.check_key for binding in node.checks}.issubset(
            contract.checks
        ):
            raise PreconditionFailed(
                ErrorCode.PLAN_NOT_READY, f"Missing proof obligations for {node.task_key}"
            )
        if node.task_kind.value == "unit" and f"{node.item_key}#gate" not in selected:
            raise PreconditionFailed(
                ErrorCode.PLAN_NOT_READY, f"Select {node.item_key}#gate for item acceptance"
            )
        if (
            node.review is not None
            and node.review.value == "required"
            and selected[node.task_key].review_mode != "required"
        ):
            raise PreconditionFailed(ErrorCode.PLAN_NOT_READY, f"Missing required review for {node.task_key}")
    if any(
        edge.dependent in selected and edge.prerequisite not in contracts[edge.dependent].depends_on
        for edge in graph.edges
    ):
        raise PreconditionFailed(ErrorCode.PLAN_NOT_READY, "Selected run is missing mandatory prerequisites")
    config_snapshot = {
        **config_snapshot,
        "planner.excluded_paths": {
            item.key: list(item.scope.exclude)
            for item in revision.items
            if item.scope and item.scope.exclude and (item.key in selected or f"{item.key}#gate" in selected)
        },
        "planner.acceptance_scope": "revision"
        if set(selected) == {node.task_key for node in graph.tasks}
        else "selection",
    }
    has_gate_checks = any(
        bool(t.checks) for t in tasks if t.kind in {TaskKind.ITEM_GATE, TaskKind.PHASE_GATE}
    )
    wf = (
        dict(workflow_definition)
        if workflow_definition is not None
        else default_workflow_for_run_kind(
            RunKind.PLAN,
            review_required=any(t.review_required for t in spec.tasks),
            has_checks=any(bool(t.checks) for t in spec.tasks),
            has_gate_checks=has_gate_checks,
        )
    )
    bundle = ExecutionBundle.from_spec(
        run_id=resolved_run_id,
        spec=spec,
        workflow_definition=wf,
        config_snapshot=config_snapshot,
        policy_digest=policy_digest or canonical_digest({"policy": "default"}),
        resource_pins=resource_pins,
        created_at=now,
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
    wf = default_workflow_for_run_kind(RunKind.ADHOC, has_checks=bool(request.checks))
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
            "materials": [mat.to_dict() for mat in request.materials],
            "limits": request.limits.to_dict(),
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
