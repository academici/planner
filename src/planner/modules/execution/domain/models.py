"""Core server-side execution domain models: Run, ExecutionBundle, Task, Attempt, Stage, Assignment."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, cast, override
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.ids import (
    AttemptId,
    EntityId,
    HostId,
    PlanId,
    PrincipalId,
    ProjectId,
    ResourceVersionId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.modules.planning.public import ExecutionSpec, validate_execution_spec

__all__ = [
    "ACTIVE_RUN_STATUSES",
    "TERMINAL_RUN_STATUSES",
    "TERMINAL_TASK_STATUSES",
    "Assignment",
    "AssignmentLease",
    "AssignmentState",
    "Attempt",
    "AttemptStage",
    "AttemptState",
    "CheckExecution",
    "DecisionRecord",
    "EdgeKind",
    "ExecutionBundle",
    "ResourcePin",
    "Run",
    "RunKind",
    "RunStatus",
    "RunTask",
    "RunTaskEdge",
    "StageState",
    "TaskKind",
    "TaskStatus",
    "canonical_digest",
    "default_workflow_for_run_kind",
    "freeze_json",
    "thaw_json",
]

_DIGEST_RE: Final = re.compile(r"sha256:[0-9a-f]{64}")


class FrozenJsonMap(Mapping[str, Any]):
    """Immutable, deepcopy-safe JSON mapping wrapper preventing nested in-place mutation."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, Any]) -> None:
        self._data: dict[str, Any] = {str(k): freeze_json(v) for k, v in data.items()}

    @override
    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    @override
    def __len__(self) -> int:
        return len(self._data)

    @override
    def __repr__(self) -> str:
        return f"FrozenJsonMap({self._data!r})"

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenJsonMap:
        return FrozenJsonMap(thaw_json(self._data))


def freeze_json(value: Any) -> Any:
    """Recursively convert nested JSON mappings/lists into read-only ``FrozenJsonMap``/``tuple``."""
    if isinstance(value, FrozenJsonMap):
        return value
    if isinstance(value, Mapping):
        mapping = cast("Mapping[Any, Any]", value)
        return FrozenJsonMap({str(k): v for k, v in mapping.items()})
    if isinstance(value, (list, tuple)):
        seq = cast("list[Any] | tuple[Any, ...]", value)
        return tuple(freeze_json(item) for item in seq)
    return value


def thaw_json(value: Any) -> Any:
    """Recursively convert nested mappings/tuples into plain JSON-serializable ``dict``/``list`` copies."""
    if isinstance(value, Mapping):
        mapping = cast("Mapping[Any, Any]", value)
        return {str(k): thaw_json(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        seq = cast("list[Any] | tuple[Any, ...]", value)
        return [thaw_json(item) for item in seq]
    return value


def canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        thaw_json(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class RunKind(StrEnum):
    PLAN = "plan"
    ADHOC = "adhoc"
    REVIEW_REQUEST = "review_request"
    PLAN_AUDIT = "plan_audit"


class RunStatus(StrEnum):
    CREATED = "created"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_RUN_STATUSES: Final = frozenset(
    {RunStatus.CREATED, RunStatus.READY, RunStatus.RUNNING, RunStatus.WAITING}
)
TERMINAL_RUN_STATUSES: Final = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})


class TaskKind(StrEnum):
    ADHOC = "adhoc"
    UNIT = "unit"
    ITEM = "item"
    ITEM_GATE = "item_gate"
    PHASE_GATE = "phase_gate"
    GROUP_REVIEW = "group_review"
    PLAN_ACCEPTANCE = "plan_acceptance"
    INTEGRATION = "integration"
    FOLLOWUP = "followup"
    PLAN_AUDIT = "plan_audit"


class TaskStatus(StrEnum):
    BLOCKED = "blocked"
    READY = "ready"
    ASSIGNED = "assigned"
    EXECUTING = "executing"
    CHECKING = "checking"
    MANUAL_PENDING = "manual_pending"
    REVIEWING = "reviewing"
    REWORK_REQUIRED = "rework_required"
    AWAITING_DECISION = "awaiting_decision"
    INTEGRATING = "integrating"
    ACCEPTED = "accepted"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


TERMINAL_TASK_STATUSES: Final = frozenset(
    {
        TaskStatus.ACCEPTED,
        TaskStatus.FAILED,
        TaskStatus.SKIPPED,
        TaskStatus.CANCELLED,
        TaskStatus.SUPERSEDED,
    }
)


class EdgeKind(StrEnum):
    BLOCKS = "blocks"
    BATCH = "batch"
    INTEGRATION = "integration"
    GATE_MEMBER = "gate_member"


class AttemptState(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class StageState(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class AssignmentState(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    EXPIRED = "expired"
    RELEASED = "released"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class ResourcePin:
    kind: str
    key: str
    resource_version_id: ResourceVersionId
    digest: str

    def __post_init__(self) -> None:
        if not _DIGEST_RE.fullmatch(self.digest):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "resource pin digest must be sha256:<64 hex>")


@dataclass(frozen=True, slots=True)
class ExecutionBundle:
    """Immutable run execution bundle tying the run to its versioned ``ExecutionSpec`` and snapshot."""

    run_id: RunId
    spec_id: str
    spec_digest: str
    spec_document: Mapping[str, Any]
    workflow_definition: Mapping[str, Any]
    config_snapshot: Mapping[str, Any]
    config_digest: str
    policy_digest: str
    resource_pins: tuple[ResourcePin, ...]
    created_at: datetime

    def __post_init__(self) -> None:
        for field_name, val in (
            ("spec_digest", self.spec_digest),
            ("config_digest", self.config_digest),
            ("policy_digest", self.policy_digest),
        ):
            if not _DIGEST_RE.fullmatch(val):
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"{field_name} must be sha256:<64 hex>",
                    details={"field": field_name},
                )
        spec_doc = thaw_json(self.spec_document)
        workflow_doc = thaw_json(self.workflow_definition)
        config_doc = thaw_json(self.config_snapshot)
        validate_execution_spec(spec_doc)
        if spec_doc.get("spec_digest") != self.spec_digest:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "ExecutionBundle spec_digest does not match spec_document.spec_digest",
                details={"bundle_digest": self.spec_digest, "document_digest": spec_doc.get("spec_digest")},
            )
        expected_spec_digest = canonical_digest({k: v for k, v in spec_doc.items() if k != "spec_digest"})
        if expected_spec_digest != self.spec_digest:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "ExecutionSpec spec_digest does not match canonical spec content",
                details={"expected": expected_spec_digest, "actual": self.spec_digest},
            )
        expected_config_digest = canonical_digest(config_doc)
        if expected_config_digest != self.config_digest:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "ExecutionBundle config_digest does not match canonical config_snapshot",
                details={"expected": expected_config_digest, "actual": self.config_digest},
            )
        object.__setattr__(self, "spec_document", freeze_json(spec_doc))
        object.__setattr__(self, "workflow_definition", freeze_json(workflow_doc))
        object.__setattr__(self, "config_snapshot", freeze_json(config_doc))

    @classmethod
    def from_spec(
        cls,
        *,
        run_id: RunId,
        spec: ExecutionSpec,
        workflow_definition: Mapping[str, Any],
        config_snapshot: Mapping[str, Any],
        policy_digest: str,
        resource_pins: tuple[ResourcePin, ...] = (),
        created_at: datetime,
    ) -> ExecutionBundle:
        validate_execution_spec(spec)
        return cls(
            run_id=run_id,
            spec_id=spec.spec_id,
            spec_digest=spec.spec_digest,
            spec_document=spec.to_dict(),
            workflow_definition=workflow_definition,
            config_snapshot=config_snapshot,
            config_digest=canonical_digest(config_snapshot),
            policy_digest=policy_digest,
            resource_pins=resource_pins,
            created_at=created_at,
        )


@dataclass(frozen=True, slots=True)
class Run:
    """Server-owned execution run (plan, adhoc, review_request, or plan_audit)."""

    id: RunId
    workspace_id: WorkspaceId
    project_id: ProjectId
    scope_id: ScopeId
    kind: RunKind
    status: RunStatus
    plan_id: PlanId | None
    revision_id: RevisionId | None
    spec_id: str
    spec_digest: str
    created_by: PrincipalId
    created_at: datetime
    updated_at: datetime
    emergency_stopped: bool = False
    max_units: int = 2
    deadline_at: datetime | None = None
    idempotency_key: str | None = None
    request_digest: str | None = None
    row_version: int = 1

    def __post_init__(self) -> None:
        if self.kind in {RunKind.PLAN, RunKind.PLAN_AUDIT}:
            if self.plan_id is None or self.revision_id is None:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"run kind {self.kind.value!r} requires plan_id and revision_id",
                )
        elif self.plan_id is not None or self.revision_id is not None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"run kind {self.kind.value!r} must not bind plan_id or revision_id",
            )
        if not _DIGEST_RE.fullmatch(self.spec_digest):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "run spec_digest must be sha256:<64 hex>")


@dataclass(frozen=True, slots=True)
class RunTask:
    """One executable unit/item/gate/adhoc/review task inside a run."""

    id: TaskId
    run_id: RunId
    workspace_id: WorkspaceId
    plan_id: PlanId | None
    revision_id: RevisionId | None
    spec_entity_id: EntityId | None
    spec_entity_kind: str | None
    display_key: str
    position: int
    kind: TaskKind
    status: TaskStatus
    work_kind: str
    profile: str
    review_mode: str
    review_profile: str | None
    declared_write_scope: tuple[Mapping[str, str], ...] | None
    checks: tuple[str, ...]
    task_digest: str
    required_host_id: HostId | None = None
    current_attempt_id: AttemptId | None = None
    attempt_count: int = 0
    check_fix_rounds: int = 0
    review_rounds: int = 0
    fencing_epoch: int = 0
    carried_forward_from_task_id: TaskId | None = None
    output_digest: str | None = None
    last_activity_at: datetime | None = None
    row_version: int = 1

    def to_scheduling_wire(self) -> dict[str, Any]:
        scope_wire = (
            None
            if self.declared_write_scope is None
            else [{"mount": r["mount"], "pattern": r["pattern"]} for r in self.declared_write_scope]
        )
        return {
            "id": str(self.id),
            "position": self.position,
            "status": self.status.value,
            "kind": self.kind.value,
            "work_kind": self.work_kind,
            "declared_write_scope": scope_wire,
            "required_host_id": None if self.required_host_id is None else str(self.required_host_id),
            "current_attempt_id": None if self.current_attempt_id is None else str(self.current_attempt_id),
        }


@dataclass(frozen=True, slots=True)
class RunTaskEdge:
    run_id: RunId
    dependent_task_id: TaskId
    prerequisite_task_id: TaskId
    kind: EdgeKind = EdgeKind.BLOCKS

    def to_wire(self) -> dict[str, str]:
        return {
            "dependent_task_id": str(self.dependent_task_id),
            "prerequisite_task_id": str(self.prerequisite_task_id),
            "kind": self.kind.value,
        }


@dataclass(frozen=True, slots=True)
class Attempt:
    id: AttemptId
    run_id: RunId
    task_id: TaskId
    attempt_no: int
    state: AttemptState
    started_at: datetime
    finished_at: datetime | None = None
    output_digest: str | None = None
    output_payload: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.output_payload is not None:
            object.__setattr__(self, "output_payload", freeze_json(self.output_payload))


@dataclass(frozen=True, slots=True)
class AttemptStage:
    id: UUID
    run_id: RunId
    task_id: TaskId
    attempt_id: AttemptId
    stage_id: str
    stage_type: str
    round_no: int
    state: StageState
    fencing_token: int
    started_at: datetime
    finished_at: datetime | None = None
    result_payload: Mapping[str, Any] | None = None
    error_code: str | None = None
    seq: int = 1
    mode: str = "normal"
    outcome_kind: str | None = None
    decision_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.result_payload is not None:
            object.__setattr__(self, "result_payload", freeze_json(self.result_payload))


@dataclass(frozen=True, slots=True)
class CheckExecution:
    """Recorded check execution proof linked to a task and optional specification check entity."""

    id: UUID
    workspace_id: WorkspaceId
    run_id: RunId
    task_id: TaskId
    revision_id: RevisionId | None
    check_spec_id: EntityId | None
    check_key: str
    outcome: str
    recorded_at: datetime

    def __post_init__(self) -> None:
        if self.outcome not in {"passed", "failed", "error"}:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"invalid check execution outcome {self.outcome!r}",
                details={"field": "outcome"},
            )


@dataclass(frozen=True, slots=True)
class Assignment:
    """Worker claim on a task attempt guarded by a strictly monotonic ``fencing_token``."""

    id: UUID
    workspace_id: WorkspaceId
    run_id: RunId
    task_id: TaskId
    attempt_id: AttemptId
    worker_id: WorkerId
    host_id: HostId
    fencing_token: int
    state: AssignmentState
    claimed_at: datetime
    finished_at: datetime | None = None
    row_version: int = 1


@dataclass(frozen=True, slots=True)
class AssignmentLease:
    assignment_id: UUID
    fencing_token: int
    heartbeat_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """Immutable audit record of one ``orch_native.decide_advance`` transition."""

    id: UUID
    run_id: RunId
    task_id: TaskId
    expected_state_version: int
    action: str
    advance_rule: str
    stage_id: str | None
    round_no: int | None
    reason_codes: tuple[str, ...]
    blocking_code: str | None
    decided_at: datetime
    decision_payload: Mapping[str, Any] = field(default_factory=dict[str, Any])
    attempt_id: AttemptId | None = None
    resulting_state_version: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "decision_payload", freeze_json(self.decision_payload))


def default_workflow_for_run_kind(
    kind: RunKind,
    *,
    review_required: bool = False,
    has_checks: bool = False,
    has_gate_checks: bool = False,
) -> dict[str, Any]:
    """Build a canonical declarative ``WorkflowDefinition`` for ``orch_native.decide_advance``."""
    if kind is RunKind.REVIEW_REQUEST:
        return {
            "id": "review-only",
            "version": "1",
            "title": "Standalone review workflow",
            "description": "Read-only independent review without planning revisions",
            "applies_to": ["review"],
            "requires_roles": ["reviewer"],
            "stages": [
                {
                    "id": "prepare",
                    "stage_type": "prepare_environment",
                    "for_kinds": ["adhoc"],
                    "role": None,
                    "optional": False,
                    "params": {},
                    "when": None,
                    "skip_when": None,
                    "on": {},
                },
                {
                    "id": "review",
                    "stage_type": "agent_review",
                    "for_kinds": ["adhoc"],
                    "role": "reviewer",
                    "optional": False,
                    "params": {},
                    "when": None,
                    "skip_when": None,
                    "on": {},
                },
            ],
        }
    if kind is RunKind.ADHOC:
        adhoc_stages: list[dict[str, Any]] = [
            {
                "id": "prepare",
                "stage_type": "prepare_environment",
                "for_kinds": ["adhoc"],
                "role": None,
                "optional": False,
                "params": {},
                "when": None,
                "skip_when": None,
                "on": {},
            },
            {
                "id": "execute",
                "stage_type": "agent_step",
                "for_kinds": ["adhoc"],
                "role": "executor",
                "optional": False,
                "params": {},
                "when": None,
                "skip_when": None,
                "on": {},
            },
        ]
        if has_checks:
            adhoc_stages.append(
                {
                    "id": "checks",
                    "stage_type": "run_checks",
                    "for_kinds": ["adhoc"],
                    "role": None,
                    "optional": False,
                    "params": {"scope": "task"},
                    "when": None,
                    "skip_when": None,
                    "on": {},
                }
            )
        return {
            "id": "ad-hoc",
            "version": "1",
            "title": "Ad-hoc project workflow",
            "description": "Direct ad-hoc ExecutionSpec workflow without quick-fix hacks",
            "applies_to": ["code", "docs", "research", "review"],
            "requires_roles": ["executor"],
            "stages": adhoc_stages,
        }
    stages: list[dict[str, Any]] = [
        {
            "id": "prepare",
            "stage_type": "prepare_environment",
            "for_kinds": ["unit", "item", "item_gate", "phase_gate", "plan_acceptance"],
            "role": None,
            "optional": False,
            "params": {},
            "when": None,
            "skip_when": None,
            "on": {},
        },
        {
            "id": "implement",
            "stage_type": "agent_step",
            "for_kinds": ["unit", "item"],
            "role": "executor",
            "optional": False,
            "params": {},
            "when": None,
            "skip_when": None,
            "on": {},
        },
        {
            "id": "checks",
            "stage_type": "run_checks",
            "for_kinds": ["unit", "item"],
            "role": None,
            "optional": False,
            "params": {"scope": "task"},
            "when": None,
            "skip_when": None,
            "on": {},
        },
    ]
    if has_gate_checks:
        stages.append(
            {
                "id": "gate-checks",
                "stage_type": "run_checks",
                "for_kinds": ["item_gate", "phase_gate"],
                "role": None,
                "optional": False,
                "params": {"scope": "gate"},
                "when": None,
                "skip_when": None,
                "on": {},
            }
        )
    if review_required:
        stages.append(
            {
                "id": "review",
                "stage_type": "agent_review",
                "for_kinds": ["unit", "item", "item_gate", "phase_gate"],
                "role": "reviewer",
                "optional": False,
                "params": {},
                "when": {"Single": {"ReviewModeIs": "required"}},
                "skip_when": None,
                "on": {},
            }
        )
    stages.extend(
        [
            {
                "id": "gate",
                "stage_type": "phase_gate",
                "for_kinds": ["item_gate", "phase_gate"],
                "role": None,
                "optional": False,
                "params": {},
                "when": None,
                "skip_when": None,
                "on": {},
            },
            {
                "id": "plan-acceptance",
                "stage_type": "plan_acceptance",
                "for_kinds": ["plan_acceptance"],
                "role": None,
                "optional": False,
                "params": {},
                "when": None,
                "skip_when": None,
                "on": {},
            },
        ]
    )
    return {
        "id": "reviewed-development",
        "version": "1",
        "title": "Planned execution workflow",
        "description": "Compiled plan revision workflow",
        "applies_to": ["code", "docs", "review"],
        "requires_roles": ["executor", "reviewer"] if review_required else ["executor"],
        "stages": stages,
    }
