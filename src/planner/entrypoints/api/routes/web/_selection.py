"""Execution selection parsing, validation, and subset compilation helpers for web routes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed, ValidationFailed
from planner.kernel.ids import PlanId, RevisionId
from planner.modules.execution.public import canonical_digest
from planner.modules.planning.public import (
    CompletionConditionSpec,
    ExecutionSpec,
    validate_execution_spec,
)

__all__ = [
    "ExecutionInputs",
    "parse_execution_inputs",
    "parse_selection_fields",
    "resolve_selected_tasks",
    "subset_execution_spec",
    "validate_selection_targets",
]


@dataclass(frozen=True, slots=True)
class ExecutionInputs:
    """Validated plan execution mode, overrides, and optional task/phase selection."""

    mode: Literal["full", "progressive_per_phase"]
    overrides: dict[str, Any]
    task_keys: tuple[str, ...]
    phases: tuple[str, ...]
    stop_after: str | None

    def normalized_selection(self) -> dict[str, Any] | None:
        sel: dict[str, Any] = {}
        if self.task_keys:
            sel["task_keys"] = list(self.task_keys)
        if self.phases:
            sel["phases"] = list(self.phases)
        if self.stop_after is not None:
            sel["stop_after"] = self.stop_after
        return sel or None

    def digest_payload(
        self,
        *,
        plan_id: PlanId,
        revision_id: RevisionId,
        revision_digest: str,
    ) -> dict[str, Any]:
        return {
            "plan_id": str(plan_id),
            "revision_id": str(revision_id),
            "revision_digest": revision_digest,
            "mode": self.mode,
            "overrides": self.overrides,
            "selection": self.normalized_selection(),
        }


def _parse_string_list(raw: object, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, Mapping)):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"{field} must be a list of non-empty strings", details={"field": field}
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in cast("Sequence[object]", raw):
        if not isinstance(item, str) or not item.strip():
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"{field} entries must be non-empty strings",
                details={"field": field},
            )
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _parse_scope_phases(raw_scope: object) -> tuple[str, ...]:
    if raw_scope is None:
        return ()
    if not isinstance(raw_scope, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "scope must be a JSON object", details={"field": "scope"}
        )
    scope_map = cast("Mapping[str, Any]", raw_scope)
    scope_kind = scope_map.get("kind")
    if scope_kind not in {"plan", "phases"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid scope.kind {scope_kind!r}",
            details={"field": "scope.kind"},
        )
    if scope_kind != "phases":
        return ()
    phases = _parse_string_list(scope_map.get("phase_keys"), "scope.phase_keys")
    if not phases:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "scope.phase_keys is required when scope.kind is 'phases'",
            details={"field": "scope.phase_keys"},
        )
    return phases


def parse_selection_fields(
    raw_selection: object,
) -> tuple[tuple[str, ...], tuple[str, ...], str | None]:
    if raw_selection is None:
        return (), (), None
    if not isinstance(raw_selection, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "selection must be a JSON object", details={"field": "selection"}
        )
    sel_map = cast("Mapping[str, Any]", raw_selection)
    unknown_fields = set(sel_map) - {"task_keys", "phases", "stop_after"}
    if unknown_fields:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported selection fields: {', '.join(sorted(unknown_fields))}",
            details={"field": "selection"},
        )
    task_keys = _parse_string_list(sel_map.get("task_keys"), "selection.task_keys")
    sel_phases = _parse_string_list(sel_map.get("phases"), "selection.phases")
    raw_stop = sel_map.get("stop_after")
    stop_after: str | None = None
    if raw_stop is not None:
        if not isinstance(raw_stop, str) or not raw_stop.strip():
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "selection.stop_after must be a non-empty string",
                details={"field": "selection.stop_after"},
            )
        stop_after = raw_stop.strip()
    return task_keys, sel_phases, stop_after


def parse_execution_inputs(body: Mapping[str, Any]) -> ExecutionInputs:
    raw_mode = body.get("mode")
    if raw_mode is None:
        mode: Literal["full", "progressive_per_phase"] = "full"
    elif raw_mode in {"full", "progressive_per_phase"}:
        mode = cast("Literal['full', 'progressive_per_phase']", raw_mode)
    else:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid execution mode {raw_mode!r}",
            details={"field": "mode"},
        )

    raw_overrides = body.get("overrides")
    if raw_overrides is None:
        overrides: dict[str, Any] = {}
    elif isinstance(raw_overrides, Mapping):
        overrides = dict(cast("Mapping[str, Any]", raw_overrides))
    else:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "overrides must be a JSON object", details={"field": "overrides"}
        )

    scope_phases = _parse_scope_phases(body.get("scope"))
    task_keys, sel_phases, stop_after = parse_selection_fields(body.get("selection"))
    phases = tuple(dict.fromkeys((*scope_phases, *sel_phases)))

    return ExecutionInputs(
        mode=mode,
        overrides=overrides,
        task_keys=task_keys,
        phases=phases,
        stop_after=stop_after,
    )


def validate_selection_targets(
    tasks_by_key: Mapping[str, Any],
    valid_phases: frozenset[str],
    inputs: ExecutionInputs,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = [
        {
            "code": "unknown_task_key",
            "severity": "error",
            "message": f"Selected task key {tk!r} does not exist in revision",
            "entity_key": tk,
            "entity_id": None,
            "pointer": None,
            "details": {"task_key": tk},
        }
        for tk in inputs.task_keys
        if tk not in tasks_by_key
    ]
    findings.extend(
        {
            "code": "unknown_phase_key",
            "severity": "error",
            "message": f"Selected phase {pk!r} does not exist in revision",
            "entity_key": pk,
            "entity_id": None,
            "pointer": None,
            "details": {"phase": pk},
        }
        for pk in inputs.phases
        if pk not in valid_phases
    )
    if inputs.stop_after is not None and inputs.stop_after not in tasks_by_key:
        findings.append(
            {
                "code": "unknown_stop_after",
                "severity": "error",
                "message": f"stop_after task {inputs.stop_after!r} does not exist in revision",
                "entity_key": inputs.stop_after,
                "entity_id": None,
                "pointer": None,
                "details": {"stop_after": inputs.stop_after},
            }
        )
    return findings


def resolve_selected_tasks(
    compiled: ExecutionSpec,
    *,
    task_phase_by_key: Mapping[str, str],
    valid_phases: frozenset[str],
    inputs: ExecutionInputs,
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    """Validate requested task/phase selection and expand with transitive prerequisite dependencies."""
    tasks_by_key = {t.task_key: t for t in compiled.tasks}
    selection_findings = validate_selection_targets(tasks_by_key, valid_phases, inputs)
    if selection_findings:
        return (), selection_findings

    has_filter = bool(inputs.task_keys or inputs.phases or inputs.stop_after is not None)
    if not has_filter:
        return tuple(t.task_key for t in compiled.tasks), []

    roots: list[str] = []
    if inputs.task_keys:
        roots.extend(inputs.task_keys)
        if inputs.phases:
            phase_set = set(inputs.phases)
            roots = [k for k in roots if task_phase_by_key.get(k) in phase_set]
    elif inputs.phases:
        phase_set = set(inputs.phases)
        roots.extend(t.task_key for t in compiled.tasks if task_phase_by_key.get(t.task_key) in phase_set)
    elif inputs.stop_after is not None:
        roots.append(inputs.stop_after)

    if inputs.stop_after is not None and inputs.stop_after not in roots:
        roots.append(inputs.stop_after)

    needed: set[str] = set()
    stack = list(roots)
    while stack:
        key = stack.pop()
        if key in needed or key not in tasks_by_key:
            continue
        needed.add(key)
        stack.extend(dep for dep in tasks_by_key[key].depends_on if dep not in needed)

    ordered = tuple(t.task_key for t in compiled.tasks if t.task_key in needed)
    if not ordered:
        selection_findings.append(
            {
                "code": "empty_selection",
                "severity": "error",
                "message": "Selection matched zero tasks in revision",
                "entity_key": None,
                "entity_id": None,
                "pointer": None,
                "details": {},
            }
        )
    return ordered, selection_findings


def subset_execution_spec(compiled: ExecutionSpec, selected_keys: frozenset[str]) -> ExecutionSpec:
    """Build a valid ``ExecutionSpec`` containing only ``selected_keys`` (preserving task order)."""
    kept_tasks = tuple(t for t in compiled.tasks if t.task_key in selected_keys)
    if not kept_tasks:
        raise PreconditionFailed(
            ErrorCode.PLAN_NOT_READY,
            "Selected task subset is empty",
        )
    if len(kept_tasks) == len(compiled.tasks):
        return compiled
    root_conditions: list[CompletionConditionSpec] = [
        CompletionConditionSpec(
            condition_id="all-tasks-succeeded",
            kind="all_tasks_succeeded",
            required=True,
            description="All selected tasks succeeded",
        )
    ]
    if any(task.checks for task in kept_tasks):
        root_conditions.append(
            CompletionConditionSpec(
                condition_id="all-checks-passed",
                kind="checks_passed",
                required=True,
                description="All bound specification checks passed",
            )
        )
    if any(task.review_required for task in kept_tasks):
        root_conditions.append(
            CompletionConditionSpec(
                condition_id="all-reviews-approved",
                kind="review_approved",
                required=True,
                description="All required reviews approved",
            )
        )
    digest_basis = {
        "schema_version": compiled.schema_version,
        "spec_id": compiled.spec_id,
        "mode": compiled.mode,
        "origin": compiled.origin.to_dict(),
        "tasks": [task.to_dict() for task in kept_tasks],
        "materials": [mat.to_dict() for mat in compiled.materials],
        "limits": compiled.limits.to_dict(),
        "completion_conditions": [cond.to_dict() for cond in root_conditions],
    }
    subset = replace(
        compiled,
        tasks=kept_tasks,
        completion_conditions=tuple(root_conditions),
        spec_digest=canonical_digest(digest_basis),
    )
    validate_execution_spec(subset)
    return subset
