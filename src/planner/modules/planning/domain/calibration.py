"""Small, explicit, plan-only inputs shared by readiness, compilation and dispatch."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed

from .review_requirement import RequiredReview

if TYPE_CHECKING:
    from .compile_graph import ExecutionGraph
    from .specification import Specification


@dataclass(frozen=True, slots=True)
class Calibration:
    preset: str
    detail: str
    blockers: str
    review_rounds: int
    rework_rounds: int
    max_units: int

    def snapshot(self) -> dict[str, Any]:
        return asdict(self)

    def instructions(self) -> str:
        detail = {
            "light": "Report the outcome and check result.",
            "balanced": "Map each acceptance criterion to evidence. Record missing evidence as blocked.",
            "strict": "Check failure, retry and rollback. Link each criterion to evidence.",
        }[self.detail]
        autonomy = {
            "owner": "Escalate blockers to the owner.",
            "local": "Resolve reversible local blockers inside scope. Escalate other blockers to the owner.",
        }[self.blockers]
        return (
            f"{detail} {autonomy} Never expand scope or authority. "
            "Escalate architecture, security, destructive actions and public contract changes. "
            "Review only against this contract. For each blocking finding cite the criterion and evidence."
        )

    def policy(self) -> dict[str, Any]:
        return {
            "review_max_rounds": self.review_rounds,
            "rework_max_rounds": self.rework_rounds,
            "question_policy": "queue" if self.blockers == "owner" else "defaults",
            "category_audience": {
                **({"local_reversible": "owner"} if self.blockers == "owner" else {}),
                "architectural": "owner",
                "authority_required": "owner",
                "cross_module": "owner",
                "bounded_ambiguity": "owner",
                "external_fact": "owner",
            },
            "advisor_enabled": False,
        }


PRESETS = {
    "fast": Calibration("fast", "light", "local", 1, 1, 2),
    "balanced": Calibration("balanced", "balanced", "local", 2, 2, 2),
    "strict": Calibration("strict", "strict", "owner", 2, 2, 1),
}
_KEYS = frozenset(Calibration.__dataclass_fields__)
_ALIASES = {
    "execution.parallel.max_units": "max_units",
    "execution.review.max_rounds": "review_rounds",
    "execution.rework.max_rounds": "rework_rounds",
}


def _invalid(field: str) -> ValidationFailed:
    return ValidationFailed(
        ErrorCode.SCHEMA_INVALID, f"Invalid plan calibration field {field!r}", details={"field": field}
    )


def parse_calibration(raw: object, base: Calibration | None = None) -> Calibration:
    if not isinstance(raw, Mapping):
        raise _invalid("calibration")
    values: dict[str, Any] = {}
    for key, value in cast("Mapping[str, Any]", raw).items():
        name = _ALIASES.get(key, key)
        if name not in _KEYS or name in values:
            raise _invalid(key)
        values[name] = value
    preset = values.get("preset", "balanced")
    if not isinstance(preset, str) or preset not in PRESETS:
        raise _invalid("preset")
    if "preset" in values or base is None:
        base = PRESETS[preset]
    for field, choices in (("detail", ("light", "balanced", "strict")), ("blockers", ("local", "owner"))):
        if field in values and values[field] not in choices:
            raise _invalid(field)
    for field, low, high in (("review_rounds", 1, 5), ("rework_rounds", 0, 5), ("max_units", 1, 32)):
        if field in values and (type(values[field]) is not int or not low <= values[field] <= high):
            raise _invalid(field)
    return replace(base, **values)


def resolve_calibration(spec: Specification, overrides: Mapping[str, Any]) -> Calibration:
    base = PRESETS["balanced"]
    namespace = "planner/calibration"
    if namespace in spec.extensions:
        ext = spec.extensions[namespace]
        if ext.get("schema_version") != 1:
            raise _invalid(f"{namespace}.schema_version")
        base = parse_calibration(ext.get("value"))
    chosen = parse_calibration(overrides, base)
    constraints = spec.execution_constraints
    cap = 1 if constraints.strategy.value == "sequential" else constraints.max_parallel_units
    return replace(chosen, max_units=min(chosen.max_units, cap)) if cap is not None else chosen


def review_caps(spec: Specification, graph: ExecutionGraph, selected: frozenset[str]) -> dict[str, int]:
    """A per-item review ceiling can only lower the run budget."""
    by_item = {
        item.key: item.review.max_rounds
        for item in spec.items
        if isinstance(item.review, RequiredReview) and item.review.max_rounds is not None
    }
    return {
        node.task_key: by_item[node.item_key]
        for node in graph.tasks
        if node.item_key is not None and node.item_key in by_item and node.task_key in selected
    }


def calibration_findings(
    graph: ExecutionGraph, selected: tuple[str, ...], profile: Calibration, spec: Specification
) -> list[dict[str, Any]]:
    """Inspect only the selected dependency closure. Never count gates as implementation work."""
    findings: list[dict[str, Any]] = []
    selected_keys = set(selected)
    gates = {
        t.item_key: t for t in graph.tasks if t.task_kind.value == "item_gate" and t.task_key in selected_keys
    }
    for item in spec.items:
        review = item.review
        if (
            isinstance(review, RequiredReview)
            and review.independence != "separate_session"
            and (item.key in gates or item.key in selected_keys)
        ):
            findings.append(
                {
                    "code": "unsupported_review_independence",
                    "severity": "error",
                    "entity_key": item.key,
                    "entity_id": str(item.id),
                    "pointer": None,
                    "details": {"requested": review.independence},
                    "message": f"Worker cannot verify {review.independence} for {item.key}.",
                }
            )
    all_gates = {t.item_key: t for t in graph.tasks if t.task_kind.value == "item_gate"}
    for task in graph.tasks:
        if task.task_key not in selected_keys or task.task_kind.value not in ("item", "unit"):
            continue
        parent = all_gates.get(task.item_key)
        if task.task_kind.value == "unit" and parent is not None and parent.task_key not in selected_keys:
            findings.append(
                {
                    "code": "missing_item_gate",
                    "severity": "error",
                    "entity_key": task.task_key,
                    "entity_id": str(task.entity_id),
                    "pointer": None,
                    "message": (
                        f"{task.task_key} excludes item acceptance. "
                        f"Select {parent.task_key} or phase {parent.phase_key}."
                    ),
                    "details": {"gate": parent.task_key, "phase": parent.phase_key},
                }
            )
        missing: list[str] = []
        gate = gates.get(task.item_key, task)
        checks = task.checks or gate.checks
        if not (task.criteria or gate.criteria or checks):
            missing.append("acceptance criterion or check")
        if profile.detail == "strict":
            if not checks and (task.criteria or gate.criteria):
                missing.append("check")
            if task.write_scope is None:
                missing.append("explicit write scope")
            if gate.review is None or gate.review.value != "required":
                missing.append("independent review")
        if missing:
            findings.append(
                {
                    "code": "incomplete_task_contract",
                    "severity": "error" if profile.detail == "strict" else "warning",
                    "message": f"{task.task_key} needs {', '.join(missing)}",
                    "entity_key": task.task_key,
                    "entity_id": str(task.entity_id),
                    "pointer": None,
                    "details": {"missing": missing},
                }
            )
    findings.extend(fragmentation_warnings(graph, selected_keys))
    return findings


def fragmentation_warnings(graph: ExecutionGraph, selected: set[str]) -> list[dict[str, Any]]:
    """Suggest consolidation only when a dependency contributes no distinct acceptance boundary."""
    units = {
        t.task_key: t
        for t in graph.tasks
        if t.task_key in selected and t.task_kind.value == "unit" and t.write_scope
    }
    warnings: list[dict[str, Any]] = []
    reported: set[str] = set()
    for edge in graph.edges:
        first = units.get(edge.prerequisite)
        second = units.get(edge.dependent)
        if first is None or second is None or second.task_key in reported:
            continue
        if (
            first.item_key != second.item_key
            or first.route != second.route
            or first.authority != second.authority
            or first.criteria
            or second.criteria
            or set(first.checks) != set(second.checks)
            or set(first.write_scope or ()) != set(second.write_scope or ())
        ):
            continue
        reported.add(second.task_key)
        warnings.append(
            {
                "code": "possible_fragmentation",
                "severity": "warning",
                "entity_key": second.task_key,
                "entity_id": str(second.entity_id),
                "pointer": None,
                "message": (
                    f"{first.task_key} and {second.task_key} share scope and checks. "
                    "Consider merging unless the intermediate result has an independent rollback or consumer."
                ),
                "details": {"prerequisite": first.task_key},
            }
        )
    return warnings
