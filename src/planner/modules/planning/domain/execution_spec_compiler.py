"""Sole compiler from an immutable planning ``Revision`` / ``Specification`` to ``ExecutionSpec`` v1.

No other module compiles revision graphs into ``ExecutionSpec``. Every compiled specification preserves
all declared ``write_scope`` rules, ``materials`` references, ``checks``, and ``review_required`` gates,
computes a canonical ``spec_digest``, and validates against the ``ai_core`` v1 ``execution_spec`` schema.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from planner.kernel._ai_core import canonical_module, contracts_module
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed, ValidationFailed
from planner.kernel.ids import EntityId
from planner.modules.planning.domain.calibration import Calibration
from planner.modules.planning.domain.compile_graph import TaskKind, TaskNode, compile_execution_graph
from planner.modules.planning.domain.item import Item
from planner.modules.planning.domain.material import Material
from planner.modules.planning.domain.phase import Phase
from planner.modules.planning.domain.reads import read_to_doc
from planner.modules.planning.domain.review_requirement import RequiredReview, ReviewMode
from planner.modules.planning.domain.revision import RevisionMeta
from planner.modules.planning.domain.specification import Specification
from planner.modules.planning.domain.unit import Unit, UnitKind

__all__ = [
    "CompletionConditionSpec",
    "ExecutionLimitsSpec",
    "ExecutionOriginSpec",
    "ExecutionSpec",
    "ExecutionStepSpec",
    "ExecutionTaskSpec",
    "MaterialRefInput",
    "ResourceRefSpec",
    "compile_revision_to_execution_spec",
    "validate_execution_spec",
]

_DIGEST_RE: Final = re.compile(r"sha256:[0-9a-f]{64}")
_EXECUTION_MODES: Final = frozenset({"ad_hoc", "review_only", "research_only", "workflow", "plan_compiled"})
_ORIGIN_SOURCES: Final = frozenset({"orch_cli", "planner_adhoc", "planner_revision", "api"})
_STEP_KINDS: Final = frozenset(
    {"prepare", "agent_step", "run_checks", "agent_review", "acceptance_gate", "integrate"}
)
_CONDITION_KINDS: Final = frozenset(
    {
        "all_tasks_succeeded",
        "all_steps_succeeded",
        "checks_passed",
        "review_approved",
        "manual_approval",
        "artifact_produced",
    }
)
_RESOURCE_KINDS: Final = frozenset(
    {"artifact", "blob", "context_manifest", "execution_spec", "prompt", "skill_bundle", "skill", "profile"}
)


def _canonical_json_digest(payload: object) -> str:
    canonical = canonical_module()
    if canonical is not None:
        digest_fn = getattr(canonical, "canonical_json_digest", None)
        if callable(digest_fn):
            return str(digest_fn(payload))
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


@dataclass(frozen=True, slots=True)
class ResourceRefSpec:
    schema_version: Literal["v1"]
    kind: Literal[
        "artifact",
        "blob",
        "context_manifest",
        "execution_spec",
        "prompt",
        "skill_bundle",
        "skill",
        "profile",
    ]
    uri: str
    digest: str
    size_bytes: int | None = None
    media_type: str | None = None
    version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "uri": self.uri,
            "digest": self.digest,
        }
        if self.size_bytes is not None:
            data["size_bytes"] = self.size_bytes
        if self.media_type is not None:
            data["media_type"] = self.media_type
        if self.version is not None:
            data["version"] = self.version
        return data


@dataclass(frozen=True, slots=True)
class ExecutionOriginSpec:
    source: Literal["orch_cli", "planner_adhoc", "planner_revision", "api"]
    ref_id: str
    revision_digest: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source,
            "ref_id": self.ref_id,
        }
        if self.revision_digest is not None:
            data["revision_digest"] = self.revision_digest
        return data


@dataclass(frozen=True, slots=True)
class ExecutionStepSpec:
    step_id: str
    kind: Literal["prepare", "agent_step", "run_checks", "agent_review", "acceptance_gate", "integrate"]
    depends_on: tuple[str, ...]
    profile: str | None = None
    instruction_ref: ResourceRefSpec | None = None
    instruction_text: str | None = None
    checks: tuple[str, ...] | None = None
    optional: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "step_id": self.step_id,
            "kind": self.kind,
            "depends_on": list(self.depends_on),
        }
        if self.profile is not None:
            data["profile"] = self.profile
        if self.instruction_ref is not None:
            data["instruction_ref"] = self.instruction_ref.to_dict()
        if self.instruction_text is not None:
            data["instruction_text"] = self.instruction_text
        if self.checks is not None:
            data["checks"] = list(self.checks)
        if self.optional is not None:
            data["optional"] = self.optional
        return data


@dataclass(frozen=True, slots=True)
class CompletionConditionSpec:
    condition_id: str
    kind: Literal[
        "all_tasks_succeeded",
        "all_steps_succeeded",
        "checks_passed",
        "review_approved",
        "manual_approval",
        "artifact_produced",
    ]
    required: bool
    description: str | None = None
    target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "condition_id": self.condition_id,
            "kind": self.kind,
            "required": self.required,
        }
        if self.description is not None:
            data["description"] = self.description
        if self.target is not None:
            data["target"] = self.target
        return data


@dataclass(frozen=True, slots=True)
class ExecutionTaskSpec:
    task_key: str
    title: str
    depends_on: tuple[str, ...]
    profile: str
    write_scope: tuple[str, ...]
    checks: tuple[str, ...]
    review_required: bool
    instruction_ref: ResourceRefSpec | None = None
    instruction_text: str | None = None
    steps: tuple[ExecutionStepSpec, ...] | None = None
    completion_conditions: tuple[CompletionConditionSpec, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "task_key": self.task_key,
            "title": self.title,
            "depends_on": list(self.depends_on),
            "profile": self.profile,
            "write_scope": list(self.write_scope),
            "checks": list(self.checks),
            "review_required": self.review_required,
        }
        if self.instruction_ref is not None:
            data["instruction_ref"] = self.instruction_ref.to_dict()
        if self.instruction_text is not None:
            data["instruction_text"] = self.instruction_text
        if self.steps is not None:
            data["steps"] = [step.to_dict() for step in self.steps]
        if self.completion_conditions is not None:
            data["completion_conditions"] = [cond.to_dict() for cond in self.completion_conditions]
        return data


@dataclass(frozen=True, slots=True)
class ExecutionLimitsSpec:
    max_attempts: int = 3
    max_rework_rounds: int = 2
    max_review_rounds: int = 2
    timeout_seconds: int = 3600

    def to_dict(self) -> dict[str, int]:
        return {
            "max_attempts": self.max_attempts,
            "max_rework_rounds": self.max_rework_rounds,
            "max_review_rounds": self.max_review_rounds,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True, slots=True)
class ExecutionSpec:
    """Versioned ``ai_core`` v1 execution specification compiled from a planner revision."""

    schema_version: Literal["v1"]
    spec_id: str
    mode: Literal["ad_hoc", "review_only", "research_only", "workflow", "plan_compiled"]
    origin: ExecutionOriginSpec
    tasks: tuple[ExecutionTaskSpec, ...]
    materials: tuple[ResourceRefSpec, ...]
    limits: ExecutionLimitsSpec
    spec_digest: str
    completion_conditions: tuple[CompletionConditionSpec, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "spec_id": self.spec_id,
            "mode": self.mode,
            "origin": self.origin.to_dict(),
            "tasks": [task.to_dict() for task in self.tasks],
            "materials": [mat.to_dict() for mat in self.materials],
            "limits": self.limits.to_dict(),
            "spec_digest": self.spec_digest,
        }
        if self.completion_conditions is not None:
            data["completion_conditions"] = [cond.to_dict() for cond in self.completion_conditions]
        return data


@dataclass(frozen=True, slots=True)
class MaterialRefInput:
    """Optional caller-supplied content-addressed override for a ``Material``."""

    uri: str
    digest: str
    kind: Literal[
        "artifact",
        "blob",
        "context_manifest",
        "execution_spec",
        "prompt",
        "skill_bundle",
        "skill",
        "profile",
    ] = "artifact"
    size_bytes: int | None = None
    media_type: str | None = None
    version: str | None = None


def _bounded(text: str, *, limit: int) -> str:
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit]


def _check_digest(digest: str, *, label: str) -> str:
    if not _DIGEST_RE.fullmatch(digest):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"invalid digest format for {label}",
            details={"field": label, "digest": digest},
        )
    return digest


def _validate_resource_ref_dict(ref: Mapping[str, Any], *, path: str) -> None:
    if ref.get("schema_version") != "v1":
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{path}.schema_version must be 'v1'")
    if ref.get("kind") not in _RESOURCE_KINDS:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{path}.kind is invalid")
    uri = ref.get("uri")
    if not isinstance(uri, str) or not (1 <= len(uri) <= 512):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{path}.uri must be 1..512 chars")
    _check_digest(str(ref.get("digest", "")), label=f"{path}.digest")


def _validate_offline_task(task_obj: object, *, idx: int) -> None:
    if not isinstance(task_obj, Mapping):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"tasks[{idx}] must be an object")
    task = cast("Mapping[str, Any]", task_obj)
    for req in ("task_key", "title", "depends_on", "profile", "write_scope", "checks", "review_required"):
        if req not in task:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"tasks[{idx}] missing {req}")
    if "instruction_ref" not in task and "instruction_text" not in task:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"tasks[{idx}] requires instruction_ref or instruction_text"
        )
    if not isinstance(task["review_required"], bool):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"tasks[{idx}].review_required must be bool")
    if "steps" in task:
        steps = task["steps"]
        if not isinstance(steps, list) or not steps:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"tasks[{idx}].steps must be non-empty")
        for s_idx, step_raw in enumerate(cast("list[object]", steps)):
            if not isinstance(step_raw, Mapping):
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"tasks[{idx}].steps[{s_idx}] invalid")
            step_obj = cast("Mapping[str, Any]", step_raw)
            if step_obj.get("kind") not in _STEP_KINDS:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"tasks[{idx}].steps[{s_idx}] invalid")


def _validate_offline_limits_and_conditions(payload: Mapping[str, Any]) -> None:
    limits_raw = payload.get("limits")
    if not isinstance(limits_raw, Mapping):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec limits must be an object")
    limits = cast("Mapping[str, Any]", limits_raw)
    if (
        int(cast("int", limits.get("max_attempts", 0))) < 1
        or int(cast("int", limits.get("max_rework_rounds", -1))) < 0
        or int(cast("int", limits.get("max_review_rounds", -1))) < 0
        or int(cast("int", limits.get("timeout_seconds", 0))) < 1
    ):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec limits out of range")
    _check_digest(str(payload.get("spec_digest", "")), label="spec_digest")
    if "completion_conditions" in payload:
        conds = payload["completion_conditions"]
        if not isinstance(conds, list) or not conds:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "completion_conditions must be non-empty")
        for c_idx, cond_raw in enumerate(cast("list[object]", conds)):
            if not isinstance(cond_raw, Mapping):
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"completion_conditions[{c_idx}] invalid")
            cond_obj = cast("Mapping[str, Any]", cond_raw)
            if cond_obj.get("kind") not in _CONDITION_KINDS:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"completion_conditions[{c_idx}] invalid")


def _validate_offline_execution_spec(payload: Mapping[str, Any]) -> None:
    if payload.get("schema_version") != "v1":
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec schema_version must be 'v1'")
    spec_id = payload.get("spec_id")
    if not isinstance(spec_id, str) or not (1 <= len(spec_id) <= 128):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec spec_id must be 1..128 chars")
    if payload.get("mode") not in _EXECUTION_MODES:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec mode is invalid")
    origin_raw = payload.get("origin")
    if not isinstance(origin_raw, Mapping):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec origin is invalid")
    origin = cast("Mapping[str, Any]", origin_raw)
    if origin.get("source") not in _ORIGIN_SOURCES:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec origin is invalid")
    ref_id = origin.get("ref_id")
    if not isinstance(ref_id, str) or not (1 <= len(ref_id) <= 128):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec origin.ref_id must be 1..128 chars")
    if "revision_digest" in origin:
        _check_digest(str(origin["revision_digest"]), label="origin.revision_digest")
    tasks = payload.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec tasks must be non-empty")
    for idx, task_obj in enumerate(cast("list[object]", tasks)):
        _validate_offline_task(task_obj, idx=idx)
    materials = payload.get("materials")
    if not isinstance(materials, list):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "ExecutionSpec materials must be a list")
    for idx, mat in enumerate(cast("list[object]", materials)):
        if not isinstance(mat, Mapping):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"materials[{idx}] must be an object")
        _validate_resource_ref_dict(cast("Mapping[str, Any]", mat), path=f"materials[{idx}]")
    _validate_offline_limits_and_conditions(payload)


def validate_execution_spec(spec: ExecutionSpec | Mapping[str, Any]) -> None:
    """Validate ``spec`` against ``ai_core`` ``execution_spec.schema.json`` (with offline guarantee)."""
    payload = spec.to_dict() if isinstance(spec, ExecutionSpec) else dict(spec)
    _validate_offline_execution_spec(payload)
    contracts = contracts_module()
    if contracts is not None:
        validate_fn = getattr(contracts, "validate_contract", None)
        if callable(validate_fn):
            try:
                validate_fn("execution_spec.schema.json", payload)
            except Exception as exc:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"compiled ExecutionSpec failed ai_core schema validation: {exc}",
                ) from exc


def _resolve_profile(
    node: TaskNode,
    *,
    unit: Unit | None,
    item: Item | None,
    default_profile: str,
    role_profiles: Mapping[str, str],
) -> str:
    if node.task_kind in {TaskKind.ITEM_GATE, TaskKind.PHASE_GATE}:
        if item is not None and isinstance(item.review, RequiredReview) and item.review.profile:
            return _bounded(item.review.profile, limit=128)
        if node.review is ReviewMode.REQUIRED:
            return _bounded(role_profiles.get("reviewer", "reviewer"), limit=128)
        return _bounded(role_profiles.get("registrar", default_profile), limit=128)
    if unit is not None:
        if unit.unit_kind is UnitKind.REVIEW:
            return _bounded(role_profiles.get("reviewer", "reviewer"), limit=128)
        if unit.unit_kind is UnitKind.PREPARATION:
            return _bounded(role_profiles.get("scout", default_profile), limit=128)
    return _bounded(default_profile, limit=128)


def _resolve_reviewer_profile(
    node: TaskNode,
    *,
    item: Item | None,
    role_profiles: Mapping[str, str],
) -> str:
    if (
        node.review is ReviewMode.REQUIRED
        and item is not None
        and isinstance(item.review, RequiredReview)
        and item.review.profile
    ):
        return _bounded(item.review.profile, limit=128)
    return _bounded(role_profiles.get("reviewer", "reviewer"), limit=128)


def _format_write_scope(node: TaskNode) -> tuple[str, ...]:
    if not node.write_scope:
        return ()
    seen: list[str] = []
    for rule in node.write_scope:
        formatted = f"{rule.mount}:{rule.pattern}" if rule.mount and rule.mount != "repo" else rule.pattern
        bounded = _bounded(formatted, limit=256)
        if bounded and bounded not in seen:
            seen.append(bounded)
    return tuple(seen)


def _format_instruction(
    spec: Specification,
    node: TaskNode,
    *,
    unit: Unit | None,
    item: Item | None,
    phase: Phase | None,
) -> tuple[str, str]:
    if unit is not None:
        title = unit.title or node.task_key
        lines = [f"Unit {unit.key}: {unit.title}", f"Goal: {unit.goal}"]
        if unit.instructions_md:
            lines.append(unit.instructions_md)
    elif item is not None:
        title = item.title or node.task_key
        lines = [f"Item {item.key}: {item.title}", f"Summary: {item.summary}", f"Why: {item.why}"]
        if item.guidance_md:
            lines.append(item.guidance_md)
    elif phase is not None:
        title = f"Phase gate: {phase.title}"
        lines = [f"Phase {phase.key}: {phase.title}", f"Goal: {phase.goal}"]
    else:
        title = node.task_key
        lines = [f"Task {node.task_key} ({node.task_kind.value})"]

    if node.criteria:
        owner = node.item_key if node.task_kind is TaskKind.ITEM_GATE else node.task_key
        criterion_by_key = {c.key: c.statement for c in spec.criteria_of(owner or node.task_key)}
        for key in node.criteria:
            statement = criterion_by_key.get(key)
            lines.append(f"- Criterion [{key}]: {statement}" if statement else f"- Criterion [{key}]")
    return _bounded(title, limit=256), "\n".join(line for line in lines if line.strip())


def _shared_contract(
    spec: Specification,
    instruction_text: str,
    calibration: Calibration,
    *,
    unit: Unit | None,
    item: Item | None,
    checks: tuple[str, ...],
    write_scope: tuple[str, ...],
) -> str:
    lines = [instruction_text, f"Plan goal: {spec.goal}"]
    if unit is not None and item is not None:
        lines.append(f"Item outcome: {item.summary}")
        lines.extend(f"- Item criterion [{c.key}]: {c.statement}" for c in spec.criteria_of(item.key))
    elif item is not None:
        for member in spec.units_of(item.key):
            lines.append(f"Unit {member.key}: {member.goal}")
            if member.checks:
                lines.append(f"Unit checks [{member.key}]: " + ", ".join(member.checks))
            lines.extend(
                f"- Unit criterion [{member.key}:{c.key}]: {c.statement}"
                for c in spec.criteria_of(member.key)
            )
    lines.extend(f"Out of scope: {excluded}" for excluded in spec.non_goals)
    lines.extend(f"Rule: {rule}" for rule in spec.rules)
    if item is not None:
        lines.extend(f"Excluded path: {path}" for path in (item.scope.exclude if item.scope else ()))
        lines.extend(f"Deliverable: {result}" for result in item.deliverables)
        lines.extend(f"Rule: {rule}" for rule in item.rules)
        reads = (*item.reads, *(unit.reads if unit is not None else ()))
        lines.extend(
            "Required read: " + json.dumps(read_to_doc(read), ensure_ascii=False)
            for read in dict.fromkeys(reads)
            if read.required
        )
    if item is not None and isinstance(item.review, RequiredReview):
        lines.append(f"Review independence: {item.review.independence}")
        lines.extend(f"Required evidence: {e}" for e in item.review.required_evidence)
    if checks:
        lines.append("Checks: " + ", ".join(checks))
    if write_scope:
        lines.append("Write scope: " + ", ".join(write_scope))
    lines.append(calibration.instructions())
    return "\n".join(lines)


def _compile_material_ref(
    material: Material,
    override: MaterialRefInput | None,
) -> ResourceRefSpec:
    if override is not None:
        return ResourceRefSpec(
            schema_version="v1",
            kind=override.kind,
            uri=_bounded(override.uri, limit=512),
            digest=_check_digest(override.digest, label=f"material.{material.key}.digest"),
            size_bytes=override.size_bytes,
            media_type=override.media_type,
            version=override.version,
        )
    if material.url:
        uri = material.url
    elif material.file_version_id is not None:
        uri = f"planner://files/{material.file_version_id}"
    elif material.path:
        mount = material.mount or "repo"
        uri = f"planner://{mount}/{material.path.lstrip('/')}"
    else:
        uri = f"planner://materials/{material.key}"

    if material.content_digest and _DIGEST_RE.fullmatch(material.content_digest):
        digest = material.content_digest
    else:
        digest = _canonical_json_digest(
            {
                "key": material.key,
                "kind": material.kind.value,
                "file_version_id": (
                    None if material.file_version_id is None else str(material.file_version_id)
                ),
                "mount": material.mount,
                "path": material.path,
                "url": material.url,
                "selector": dict(material.selector) if material.selector is not None else None,
            }
        )
    return ResourceRefSpec(
        schema_version="v1",
        kind="artifact",
        uri=_bounded(uri, limit=512),
        digest=digest,
    )


def _compile_steps_and_conditions(
    task_key: str,
    *,
    task_kind: TaskKind,
    profile: str,
    instruction_text: str,
    checks: tuple[str, ...],
    review_required: bool,
    reviewer_profile: str,
    has_criteria: bool,
) -> tuple[tuple[ExecutionStepSpec, ...], tuple[CompletionConditionSpec, ...]]:
    steps: list[ExecutionStepSpec] = []
    conds: list[CompletionConditionSpec] = []
    last_step_id: str | None = None

    if task_kind in {TaskKind.ITEM, TaskKind.UNIT}:
        steps.append(
            ExecutionStepSpec(
                step_id="execute",
                kind="agent_step",
                depends_on=(),
                profile=profile,
                instruction_text=instruction_text,
            )
        )
        last_step_id = "execute"

    if checks:
        step_id = "run-checks"
        steps.append(
            ExecutionStepSpec(
                step_id=step_id,
                kind="run_checks",
                depends_on=(last_step_id,) if last_step_id else (),
                checks=checks,
            )
        )
        last_step_id = step_id
        conds.append(
            CompletionConditionSpec(
                condition_id=f"{_bounded(task_key, limit=100)}-checks",
                kind="checks_passed",
                required=True,
                description=f"All checks pass for {task_key}",
                target=_bounded(task_key, limit=256),
            )
        )

    if review_required:
        step_id = "agent-review"
        steps.append(
            ExecutionStepSpec(
                step_id=step_id,
                kind="agent_review",
                depends_on=(last_step_id,) if last_step_id else (),
                profile=reviewer_profile,
                instruction_text=f"Independent read-only review for {task_key}\n{instruction_text}",
            )
        )
        last_step_id = step_id
        conds.append(
            CompletionConditionSpec(
                condition_id=f"{_bounded(task_key, limit=100)}-review",
                kind="review_approved",
                required=True,
                description=f"Review approved for {task_key}",
                target=_bounded(task_key, limit=256),
            )
        )

    if has_criteria or not steps:
        steps.append(
            ExecutionStepSpec(
                step_id="acceptance-gate",
                kind="acceptance_gate",
                depends_on=(last_step_id,) if last_step_id else (),
                instruction_text=f"Verify acceptance gate for {task_key}",
            )
        )

    if not conds:
        conds.append(
            CompletionConditionSpec(
                condition_id=f"{_bounded(task_key, limit=100)}-steps",
                kind="all_steps_succeeded",
                required=True,
                description=f"All steps succeeded for {task_key}",
                target=_bounded(task_key, limit=256),
            )
        )
    return tuple(steps), tuple(conds)


def compile_revision_to_execution_spec(
    spec: Specification,
    meta: RevisionMeta,
    *,
    default_profile: str = "executor",
    role_profiles: Mapping[str, str] = {},
    limits: ExecutionLimitsSpec | None = None,
    material_refs: Mapping[EntityId, MaterialRefInput] = {},
    calibration: Calibration | None = None,
    max_review_rounds: int | None = None,
) -> ExecutionSpec:
    """Compile an immutable planning revision + specification into an ``ExecutionSpec`` v1.

    This is the single authoritative compiler from a planner revision into ``orch``'s
    contract ``ExecutionSpec`` schema.
    """
    graph = compile_execution_graph(spec, meta.id)
    if not graph.tasks:
        raise PreconditionFailed(
            ErrorCode.PLAN_NOT_READY,
            "cannot compile an ExecutionSpec from a revision with zero tasks",
            details={"plan_id": str(meta.plan_id), "revision_id": str(meta.id)},
        )

    units_by_id = {unit.id: unit for unit in spec.units}
    items_by_key = {item.key: item for item in spec.items}
    phases_by_id = {phase.id: phase for phase in spec.phases}

    edges_by_dependent: dict[str, list[str]] = {}
    for edge in graph.edges:
        edges_by_dependent.setdefault(edge.dependent, []).append(edge.prerequisite)

    compiled_tasks: list[ExecutionTaskSpec] = []
    derived_max_review_rounds = 0

    for node in graph.tasks:
        unit = units_by_id.get(node.entity_id) if node.task_kind is TaskKind.UNIT else None
        item = items_by_key.get(node.item_key) if node.item_key is not None else None
        phase = phases_by_id.get(node.entity_id) if node.task_kind is TaskKind.PHASE_GATE else None

        profile = _resolve_profile(
            node,
            unit=unit,
            item=item,
            default_profile=default_profile,
            role_profiles=role_profiles,
        )
        reviewer_profile = _resolve_reviewer_profile(node, item=item, role_profiles=role_profiles)
        title, instruction_text = _format_instruction(spec, node, unit=unit, item=item, phase=phase)
        write_scope = _format_write_scope(node)
        checks = tuple(_bounded(binding.check_key, limit=128) for binding in node.checks)
        if calibration is not None:
            instruction_text = _shared_contract(
                spec,
                instruction_text,
                calibration,
                unit=unit,
                item=item,
                checks=checks,
                write_scope=write_scope,
            )
        review_required = node.review is ReviewMode.REQUIRED
        if (
            review_required
            and item is not None
            and isinstance(item.review, RequiredReview)
            and item.review.max_rounds is not None
        ):
            derived_max_review_rounds = max(derived_max_review_rounds, item.review.max_rounds)

        deps = tuple(sorted(set(edges_by_dependent.get(node.task_key, ()))))
        steps, task_conditions = _compile_steps_and_conditions(
            node.task_key,
            task_kind=node.task_kind,
            profile=profile,
            instruction_text=instruction_text,
            checks=checks,
            review_required=review_required,
            reviewer_profile=reviewer_profile,
            has_criteria=bool(node.criteria),
        )
        # Freeze acceptance independently of localized role instructions (ExecutionSpec v1).
        owner = node.task_key.removesuffix("#gate")
        for criterion in spec.criteria_of(owner):
            mode = criterion.verification_mode.value
            task_conditions += (
                CompletionConditionSpec(
                    condition_id=f"criterion:{mode}:{criterion.id}",
                    kind="checks_passed"
                    if mode == "check"
                    else ("manual_approval" if mode == "manual" else "review_approved"),
                    required=True,
                    target=criterion.key,
                    description=_bounded(criterion.statement, limit=500) or None,
                ),
            )
        compiled_tasks.append(
            ExecutionTaskSpec(
                task_key=_bounded(node.task_key, limit=128),
                title=title,
                depends_on=deps,
                profile=profile,
                write_scope=write_scope,
                checks=checks,
                review_required=review_required,
                instruction_text=instruction_text,
                steps=steps,
                completion_conditions=task_conditions,
            )
        )

    compiled_materials = tuple(
        _compile_material_ref(material, material_refs.get(material.id)) for material in spec.materials
    )
    if calibration is not None:
        max_review_rounds = calibration.review_rounds
    resolved_limits = limits or ExecutionLimitsSpec(
        max_attempts=3,
        max_rework_rounds=calibration.rework_rounds if calibration is not None else 2,
        max_review_rounds=max_review_rounds
        if max_review_rounds is not None
        else max(2, derived_max_review_rounds),
        timeout_seconds=3600,
    )

    root_conditions: list[CompletionConditionSpec] = [
        CompletionConditionSpec(
            condition_id="all-tasks-succeeded",
            kind="all_tasks_succeeded",
            required=True,
            description=f"All tasks in revision {meta.revision_no} succeeded",
        )
    ]
    if any(task.checks for task in compiled_tasks):
        root_conditions.append(
            CompletionConditionSpec(
                condition_id="all-checks-passed",
                kind="checks_passed",
                required=True,
                description="All bound specification checks passed",
            )
        )
    if any(task.review_required for task in compiled_tasks):
        root_conditions.append(
            CompletionConditionSpec(
                condition_id="all-reviews-approved",
                kind="review_approved",
                required=True,
                description="All required reviews approved",
            )
        )

    origin = ExecutionOriginSpec(
        source="planner_revision",
        ref_id=_bounded(str(meta.id), limit=128),
        revision_digest=_check_digest(meta.content_digest, label="meta.content_digest"),
    )
    spec_id = _bounded(f"plan-{meta.plan_id}-rev-{meta.revision_no}", limit=128)
    digest_basis = {
        "schema_version": "v1",
        "spec_id": spec_id,
        "mode": "plan_compiled",
        "origin": origin.to_dict(),
        "tasks": [task.to_dict() for task in compiled_tasks],
        "materials": [mat.to_dict() for mat in compiled_materials],
        "limits": resolved_limits.to_dict(),
        "completion_conditions": [cond.to_dict() for cond in root_conditions],
    }
    spec_digest = _canonical_json_digest(digest_basis)

    compiled = ExecutionSpec(
        schema_version="v1",
        spec_id=spec_id,
        mode="plan_compiled",
        origin=origin,
        tasks=tuple(compiled_tasks),
        materials=compiled_materials,
        limits=resolved_limits,
        completion_conditions=tuple(root_conditions),
        spec_digest=spec_digest,
    )
    validate_execution_spec(compiled)
    return compiled
