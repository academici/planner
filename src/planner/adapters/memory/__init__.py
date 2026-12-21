"""In-memory implementations of the repository ports, used by tests and the embedded memory backend.

``uow.py`` holds the transactional backend; ``core/`` and each ``<module>/`` subpackage expose a
``REPOSITORIES`` table that bootstrap merges. Policy in-memory repository adapters live here as
``POLICY_REPOSITORIES`` matching the PostgreSQL policy adapters' behavior.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final, cast
from uuid import UUID

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    Forbidden,
    InternalError,
    NotFound,
    PreconditionFailed,
    ValidationFailed,
)
from planner.kernel.ids import (
    AttemptId,
    ContextManifestId,
    HostId,
    PlanId,
    ProjectId,
    RunId,
    ScopeId,
    TaskId,
    ToolIntentId,
    WorkspaceId,
)
from planner.kernel.pagination import Cursor, Page, validate_cursor, validate_page_limit
from planner.modules.context.domain.manifest import StoredContextManifest
from planner.modules.context.ports import ContextManifestRepository
from planner.modules.execution.domain.governance import (
    BudgetAccount,
    BudgetReservation,
    CarryForwardRecord,
    DecisionAnswer,
    DecisionRequest,
    DecisionRequestStatus,
    PlanAcceptanceRecord,
    ReviewRecord,
    ReviewRequestRecord,
)
from planner.modules.execution.domain.models import (
    Assignment,
    AssignmentLease,
    AssignmentState,
    Attempt,
    AttemptStage,
    CheckExecution,
    DecisionRecord,
    ExecutionBundle,
    Run,
    RunStatus,
    RunTask,
    RunTaskEdge,
    TaskStatus,
    thaw_json,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    BudgetRepository,
    CarryForwardRepository,
    CheckExecutionRepository,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    InboxRepository,
    PlanAcceptanceRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.policy.domain.approval import Approval, ApprovalDecision, ApprovalId
from planner.modules.policy.domain.tool_intent import (
    ACTIVE_STATES,
    EffectKind,
    IntentState,
    ToolDecisionRecord,
    ToolIntent,
)
from planner.modules.policy.ports import (
    ApprovalRepository,
    DecisionAuditRepository,
    ToolIntentRepository,
)
from planner.modules.runtimes.domain.capability import CapabilityVerificationRecord
from planner.modules.runtimes.domain.catalog import ModelCatalog
from planner.modules.runtimes.domain.host_registry import (
    HostModelAvailability,
    HostRuntimeRecord,
    ProjectRuntimePolicy,
)
from planner.modules.runtimes.ports import (
    CapabilityVerificationRepository,
    HostRuntimeRepository,
    ModelCatalogRepository,
    ProjectRuntimePolicyRepository,
)

__all__ = [
    "CONTEXT_REPOSITORIES",
    "CONTEXT_STATE_KEY",
    "EXECUTION_REPOSITORIES",
    "EXECUTION_STATE_KEY",
    "POLICY_REPOSITORIES",
    "POLICY_STATE_KEY",
    "RUNTIMES_REPOSITORIES",
    "RUNTIMES_STATE_KEY",
    "MemoryApprovalRepository",
    "MemoryAssignmentRepository",
    "MemoryAttemptRepository",
    "MemoryBudgetRepository",
    "MemoryCapabilityVerificationRepository",
    "MemoryCarryForwardRepository",
    "MemoryCheckExecutionRepository",
    "MemoryContextManifestRepository",
    "MemoryContextState",
    "MemoryDecisionAuditRepository",
    "MemoryDecisionRecordRepository",
    "MemoryExecutionBundleRepository",
    "MemoryExecutionState",
    "MemoryHostRuntimeRepository",
    "MemoryInboxRepository",
    "MemoryModelCatalogRepository",
    "MemoryPlanAcceptanceRepository",
    "MemoryPolicyState",
    "MemoryProjectRuntimePolicyRepository",
    "MemoryReviewRepository",
    "MemoryRunRepository",
    "MemoryRunTaskRepository",
    "MemoryRuntimesState",
    "MemoryToolIntentRepository",
    "context_state",
    "execution_state",
    "policy_state",
    "runtimes_state",
]

POLICY_STATE_KEY: Final = "policy"
_POLICY_KEPT: Final = (
    "workspace_id",
    "scope_id",
    "subject_ref",
    "actor_id",
    "kind",
    "normalized_args",
    "args_digest",
    "risk",
    "reason",
    "created_at",
    "expires_at",
)


@dataclass
class MemoryPolicyState:
    intents: dict[ToolIntentId, ToolIntent] = field(default_factory=dict[ToolIntentId, ToolIntent])
    approvals: dict[ApprovalId, Approval] = field(default_factory=dict[ApprovalId, Approval])
    audit: list[ToolDecisionRecord] = field(default_factory=list[ToolDecisionRecord])


def policy_state(state: MemoryBackendState) -> MemoryPolicyState:
    found = state.modules.get(POLICY_STATE_KEY)
    if found is None:
        found = MemoryPolicyState()
        state.modules[POLICY_STATE_KEY] = found
    if not isinstance(found, MemoryPolicyState):
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "policy memory state is malformed",
            details={"module": POLICY_STATE_KEY},
        )
    return found


def _bad_cursor() -> ValidationFailed:
    return ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid page cursor", details={"field": "after"})


def _encode_cursor(moment: datetime, intent_id: ToolIntentId) -> Cursor:
    raw = json.dumps([moment.isoformat(), str(intent_id)], separators=(",", ":")).encode("utf-8")
    return validate_cursor(base64.urlsafe_b64encode(raw).decode("ascii"))


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        parts = json.loads(base64.urlsafe_b64decode(validate_cursor(cursor).encode("ascii")))
        items = cast("list[object]", parts) if isinstance(parts, list) else []
        if len(items) != 2 or not all(isinstance(item, str) for item in items):
            raise ValueError("cursor shape")
        return datetime.fromisoformat(cast("str", items[0])).isoformat(), cast("str", items[1])
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise _bad_cursor() from None


class _PolicyTables:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables: MemoryPolicyState = policy_state(state)

    def _writable(self) -> MemoryPolicyState:
        self._state.core.require_writable()
        return self._tables


class MemoryToolIntentRepository(_PolicyTables):
    def get(self, intent_id: ToolIntentId) -> ToolIntent:
        found = self._tables.intents.get(intent_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "tool intent not found",
                details={"kind": "tool_intent", "ref": str(intent_id)},
            )
        return deepcopy(found)

    def get_for_update(self, intent_id: ToolIntentId) -> ToolIntent:
        return self.get(intent_id)

    def _open(self, scope_id: ScopeId, kind: EffectKind, digest: str) -> ToolIntent | None:
        return next(
            (
                item
                for item in self._tables.intents.values()
                if item.scope_id == scope_id
                and item.kind == kind
                and item.args_digest == digest
                and IntentState(item.state) in ACTIVE_STATES
            ),
            None,
        )

    def add(self, intent: ToolIntent) -> None:
        tables = self._writable()
        if intent.id in tables.intents or (
            IntentState(intent.state) in ACTIVE_STATES
            and self._open(intent.scope_id, intent.kind, intent.args_digest) is not None
        ):
            raise Conflict(
                ErrorCode.ALREADY_EXISTS, "tool intent already exists", details={"kind": "tool_intent"}
            )
        tables.intents[intent.id] = deepcopy(intent)

    def save(self, intent: ToolIntent, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(intent.id)
        if current.row_version != expected_version:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"version conflict: expected {expected_version}, actual {current.row_version}",
                details={"kind": "tool_intent", "expected": expected_version, "actual": current.row_version},
            )
        changed = [name for name in _POLICY_KEPT if getattr(current, name) != getattr(intent, name)]
        if changed:
            raise ValueError(f"a stored tool intent keeps its {', '.join(changed)}")
        tables.intents[intent.id] = deepcopy(intent)

    def find_active(self, scope_id: ScopeId, kind: EffectKind, args_digest: str) -> ToolIntent | None:
        found = self._open(scope_id, kind, args_digest)
        return None if found is None else deepcopy(found)

    def list(
        self,
        *,
        workspace_id: WorkspaceId,
        scope_id: ScopeId | None,
        state: IntentState | None,
        after: str | None,
        limit: int,
    ) -> Page[ToolIntent]:
        limit = validate_page_limit(limit)
        rows = sorted(
            (
                item
                for item in self._tables.intents.values()
                if item.workspace_id == workspace_id
                and (scope_id is None or item.scope_id == scope_id)
                and (state is None or item.state == state)
            ),
            key=lambda item: (item.created_at, str(item.id)),
        )
        if after is not None:
            start = _decode_cursor(after)
            rows = [item for item in rows if (item.created_at.isoformat(), str(item.id)) > start]
        items = [deepcopy(item) for item in rows[:limit]]
        following = _encode_cursor(items[-1].created_at, items[-1].id) if len(rows) > limit else None
        return Page(items=tuple(items), next=following)

    def expired(self, now: datetime, *, limit: int) -> tuple[ToolIntent, ...]:
        usable = {
            approval.intent_id
            for approval in self._tables.approvals.values()
            if approval.decision is ApprovalDecision.APPROVE and approval.expires_at > now
        }
        due = [
            item
            for item in self._tables.intents.values()
            if (item.state is IntentState.PROPOSED and item.expires_at <= now)
            or (item.state is IntentState.APPROVED and item.id not in usable)
        ]
        due.sort(key=lambda item: (item.expires_at, str(item.id)))
        return tuple(deepcopy(item) for item in due[:limit])


class MemoryApprovalRepository(_PolicyTables):
    def add(self, approval: Approval) -> None:
        tables = self._writable()
        if approval.id in tables.approvals:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "approval already exists", details={"kind": "approval"})
        tables.approvals[approval.id] = approval

    def for_intent(self, intent_id: ToolIntentId) -> tuple[Approval, ...]:
        return tuple(
            sorted(
                (item for item in self._tables.approvals.values() if item.intent_id == intent_id),
                key=lambda item: (item.created_at, str(item.id)),
            )
        )

    def mark_used(self, approval_id: ApprovalId, used_at: datetime) -> None:
        tables = self._writable()
        found = tables.approvals.get(approval_id)
        if found is None or found.used_at is not None or found.decision is not ApprovalDecision.APPROVE:
            raise Forbidden(
                ErrorCode.APPROVAL_MISMATCH,
                "the approval has been used",
                details={"reason": "already_used", "approval_id": str(approval_id)},
            )
        tables.approvals[approval_id] = replace(found, used_at=used_at)


class MemoryDecisionAuditRepository(_PolicyTables):
    def add_many(self, records: Sequence[ToolDecisionRecord]) -> None:
        self._writable().audit.extend(records)

    def for_scope(
        self, scope_id: ScopeId, *, operation: str | None = None, limit: int = 200
    ) -> tuple[ToolDecisionRecord, ...]:
        rows = sorted(
            (
                item
                for item in self._tables.audit
                if item.scope_id == scope_id and (operation is None or item.operation == operation)
            ),
            key=lambda item: (item.at, str(item.id)),
        )
        return tuple(rows[:limit])


POLICY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        ToolIntentRepository: MemoryToolIntentRepository,
        ApprovalRepository: MemoryApprovalRepository,
        DecisionAuditRepository: MemoryDecisionAuditRepository,
    }
)


# ---------------------------------------------------------------------------
# Runtimes in-memory repositories
# ---------------------------------------------------------------------------

RUNTIMES_STATE_KEY: Final = "runtimes"


@dataclass
class MemoryRuntimesState:
    host_runtimes: dict[tuple[WorkspaceId, HostId, str], HostRuntimeRecord] = field(
        default_factory=dict[tuple[WorkspaceId, HostId, str], HostRuntimeRecord]
    )
    model_availability: dict[tuple[WorkspaceId, HostId, str, str, str], HostModelAvailability] = field(
        default_factory=dict[tuple[WorkspaceId, HostId, str, str, str], HostModelAvailability]
    )
    verifications: list[CapabilityVerificationRecord] = field(
        default_factory=list[CapabilityVerificationRecord]
    )
    catalogs: dict[WorkspaceId, ModelCatalog] = field(default_factory=dict[WorkspaceId, ModelCatalog])
    project_policies: dict[ProjectId, ProjectRuntimePolicy] = field(
        default_factory=dict[ProjectId, ProjectRuntimePolicy]
    )


def runtimes_state(state: MemoryBackendState) -> MemoryRuntimesState:
    found = state.modules.get(RUNTIMES_STATE_KEY)
    if found is None:
        found = MemoryRuntimesState()
        state.modules[RUNTIMES_STATE_KEY] = found
    if not isinstance(found, MemoryRuntimesState):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "runtimes memory state is malformed")
    return found


class _RuntimesTables:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = runtimes_state(state)

    def _writable(self) -> MemoryRuntimesState:
        self._state.core.require_writable()
        return self._tables


class MemoryHostRuntimeRepository(_RuntimesTables):
    def upsert_many(self, records: Sequence[HostRuntimeRecord]) -> None:
        tables = self._writable()
        for item in records:
            tables.host_runtimes[(item.workspace_id, item.host_id, item.runtime_id)] = item

    def for_host(self, workspace_id: WorkspaceId, host_id: HostId) -> tuple[HostRuntimeRecord, ...]:
        rows = [
            item
            for item in self._tables.host_runtimes.values()
            if item.workspace_id == workspace_id and item.host_id == host_id
        ]
        rows.sort(key=lambda r: r.runtime_id)
        return tuple(rows)

    def list_workspace(self, workspace_id: WorkspaceId) -> tuple[HostRuntimeRecord, ...]:
        rows = [item for item in self._tables.host_runtimes.values() if item.workspace_id == workspace_id]
        rows.sort(key=lambda r: (str(r.host_id), r.runtime_id))
        return tuple(rows)

    def set_model_availability(self, records: Sequence[HostModelAvailability]) -> None:
        tables = self._writable()
        for item in records:
            key = (item.workspace_id, item.host_id, item.runtime_id, item.model_id, item.effort)
            tables.model_availability[key] = item

    def model_availability_for_host(
        self, workspace_id: WorkspaceId, host_id: HostId
    ) -> tuple[HostModelAvailability, ...]:
        rows = [
            item
            for item in self._tables.model_availability.values()
            if item.workspace_id == workspace_id and item.host_id == host_id
        ]
        rows.sort(key=lambda r: (r.runtime_id, r.model_id, r.effort))
        return tuple(rows)


class MemoryCapabilityVerificationRepository(_RuntimesTables):
    def record(self, item: CapabilityVerificationRecord) -> None:
        self._writable().verifications.append(item)

    def for_host_runtime(
        self,
        workspace_id: WorkspaceId,
        host_id: HostId,
        runtime_id: str,
        *,
        adapter_version: str | None = None,
    ) -> tuple[CapabilityVerificationRecord, ...]:
        rows = [
            item
            for item in self._tables.verifications
            if item.workspace_id == workspace_id
            and item.host_id == host_id
            and item.runtime_id == runtime_id
            and (adapter_version is None or item.adapter_version == adapter_version)
        ]
        rows.sort(key=lambda r: (r.verified_at, str(r.id)))
        return tuple(rows)


class MemoryModelCatalogRepository(_RuntimesTables):
    def get_active(self, workspace_id: WorkspaceId) -> ModelCatalog | None:
        return self._tables.catalogs.get(workspace_id)

    def save_active(self, workspace_id: WorkspaceId, catalog: ModelCatalog) -> None:
        self._writable().catalogs[workspace_id] = catalog


class MemoryProjectRuntimePolicyRepository(_RuntimesTables):
    def get(self, project_id: ProjectId) -> ProjectRuntimePolicy | None:
        return self._tables.project_policies.get(project_id)

    def save(self, policy: ProjectRuntimePolicy) -> None:
        self._writable().project_policies[policy.project_id] = policy


RUNTIMES_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        HostRuntimeRepository: MemoryHostRuntimeRepository,
        CapabilityVerificationRepository: MemoryCapabilityVerificationRepository,
        ModelCatalogRepository: MemoryModelCatalogRepository,
        ProjectRuntimePolicyRepository: MemoryProjectRuntimePolicyRepository,
    }
)


# ---------------------------------------------------------------------------
# Context in-memory repositories
# ---------------------------------------------------------------------------

CONTEXT_STATE_KEY: Final = "context"


@dataclass
class MemoryContextState:
    manifests: dict[ContextManifestId, StoredContextManifest] = field(
        default_factory=dict[ContextManifestId, StoredContextManifest]
    )


def context_state(state: MemoryBackendState) -> MemoryContextState:
    found = state.modules.get(CONTEXT_STATE_KEY)
    if found is None:
        found = MemoryContextState()
        state.modules[CONTEXT_STATE_KEY] = found
    if not isinstance(found, MemoryContextState):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "context memory state is malformed")
    return found


class MemoryContextManifestRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = context_state(state)

    def _writable(self) -> MemoryContextState:
        self._state.core.require_writable()
        return self._tables

    def get(self, manifest_id: ContextManifestId) -> StoredContextManifest:
        found = self._tables.manifests.get(manifest_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "context manifest not found",
                details={"kind": "context_manifest", "ref": str(manifest_id)},
            )
        return deepcopy(found)

    def add(self, manifest: StoredContextManifest) -> None:
        tables = self._writable()
        if manifest.id in tables.manifests:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "context manifest already exists")
        tables.manifests[manifest.id] = deepcopy(manifest)

    def save_finalized(self, manifest: StoredContextManifest, *, expected_version: int) -> None:
        tables = self._writable()
        current = self._tables.manifests.get(manifest.id)
        if current is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "context manifest not found",
                details={"kind": "context_manifest", "ref": str(manifest.id)},
            )
        if current.row_version != expected_version:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"manifest version conflict: expected {expected_version}, actual {current.row_version}",
            )
        tables.manifests[manifest.id] = deepcopy(manifest)

    def list_for_run(self, run_id: RunId) -> tuple[StoredContextManifest, ...]:
        rows = [item for item in self._tables.manifests.values() if item.run_id == run_id]
        epoch = datetime.min.replace(tzinfo=UTC)
        rows.sort(key=lambda m: (m.created_at or epoch, str(m.id)))
        return tuple(rows)

    def latest_for_task(self, task_id: TaskId) -> StoredContextManifest | None:
        rows = [item for item in self._tables.manifests.values() if item.task_id == task_id]
        if not rows:
            return None
        epoch = datetime.min.replace(tzinfo=UTC)
        rows.sort(key=lambda m: (m.created_at or epoch, str(m.id)))
        return rows[-1]


CONTEXT_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        ContextManifestRepository: MemoryContextManifestRepository,
    }
)


# ---------------------------------------------------------------------------
# Execution in-memory repositories
# ---------------------------------------------------------------------------

EXECUTION_STATE_KEY: Final = "execution"


@dataclass
class MemoryExecutionState:
    runs: dict[RunId, Run] = field(default_factory=dict[RunId, Run])
    bundles: dict[RunId, ExecutionBundle] = field(default_factory=dict[RunId, ExecutionBundle])
    tasks: dict[TaskId, RunTask] = field(default_factory=dict[TaskId, RunTask])
    edges: dict[RunId, list[RunTaskEdge]] = field(default_factory=dict[RunId, list[RunTaskEdge]])
    attempts: dict[AttemptId, Attempt] = field(default_factory=dict[AttemptId, Attempt])
    stages: dict[UUID, AttemptStage] = field(default_factory=dict[UUID, AttemptStage])
    assignments: dict[UUID, Assignment] = field(default_factory=dict[UUID, Assignment])
    leases: dict[UUID, AssignmentLease] = field(default_factory=dict[UUID, AssignmentLease])
    decisions: list[DecisionRecord] = field(default_factory=list[DecisionRecord])
    budgets: dict[UUID, BudgetAccount] = field(default_factory=dict[UUID, BudgetAccount])
    reservations: dict[UUID, BudgetReservation] = field(default_factory=dict[UUID, BudgetReservation])
    inbox_requests: dict[UUID, DecisionRequest] = field(default_factory=dict[UUID, DecisionRequest])
    inbox_answers: list[DecisionAnswer] = field(default_factory=list[DecisionAnswer])
    review_requests: dict[RunId, ReviewRequestRecord] = field(
        default_factory=dict[RunId, ReviewRequestRecord]
    )
    reviews: list[ReviewRecord] = field(default_factory=list[ReviewRecord])
    carry_forwards: list[CarryForwardRecord] = field(default_factory=list[CarryForwardRecord])
    acceptances: list[PlanAcceptanceRecord] = field(default_factory=list[PlanAcceptanceRecord])
    check_executions: list[CheckExecution] = field(default_factory=list[CheckExecution])


def execution_state(state: MemoryBackendState) -> MemoryExecutionState:
    found = state.modules.get(EXECUTION_STATE_KEY)
    if found is None:
        found = MemoryExecutionState()
        state.modules[EXECUTION_STATE_KEY] = found
    if not isinstance(found, MemoryExecutionState):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "execution memory state is malformed")
    return found


class _ExecutionTables:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = execution_state(state)

    def _writable(self) -> MemoryExecutionState:
        self._state.core.require_writable()
        return self._tables


class MemoryRunRepository(_ExecutionTables):
    def get(self, run_id: RunId) -> Run:
        found = self._tables.runs.get(run_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "run not found", details={"kind": "run", "ref": str(run_id)})
        return found

    def add(self, run: Run) -> None:
        tables = self._writable()
        if run.id in tables.runs:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "run already exists")
        tables.runs[run.id] = run

    def save(self, run: Run, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(run.id)
        if current.row_version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "run version conflict")
        tables.runs[run.id] = run

    def lock_dispatch(self, project_id: ProjectId) -> None:
        """The in-memory unit of work already holds the backend lock."""

    def list_active_for_project(self, project_id: ProjectId) -> tuple[Run, ...]:
        active = {RunStatus.CREATED, RunStatus.READY, RunStatus.RUNNING, RunStatus.PAUSED, RunStatus.WAITING}
        rows = [
            item
            for item in self._tables.runs.values()
            if item.project_id == project_id and item.status in active
        ]
        rows.sort(key=lambda r: (r.created_at, str(r.id)))
        return tuple(rows)

    def list_active(self, *, limit: int = 100) -> tuple[Run, ...]:
        active = {RunStatus.CREATED, RunStatus.READY, RunStatus.RUNNING, RunStatus.PAUSED, RunStatus.WAITING}
        rows = [item for item in self._tables.runs.values() if item.status in active]
        rows.sort(key=lambda r: (r.created_at, str(r.id)))
        return tuple(rows[:limit])

    def list_overdue(self, *, now: datetime, limit: int = 100) -> tuple[Run, ...]:
        active = {RunStatus.CREATED, RunStatus.READY, RunStatus.RUNNING, RunStatus.PAUSED, RunStatus.WAITING}
        rows = [
            item
            for item in self._tables.runs.values()
            if item.status in active and item.deadline_at is not None and item.deadline_at <= now
        ]
        rows.sort(key=lambda r: (r.deadline_at or now, str(r.id)))
        return tuple(rows[:limit])

    def find_by_idempotency(self, project_id: ProjectId, idempotency_key: str) -> Run | None:
        return next(
            (
                item
                for item in self._tables.runs.values()
                if item.project_id == project_id and item.idempotency_key == idempotency_key
            ),
            None,
        )


class MemoryExecutionBundleRepository(_ExecutionTables):
    @staticmethod
    def _clone(bundle: ExecutionBundle) -> ExecutionBundle:
        return ExecutionBundle(
            run_id=bundle.run_id,
            spec_id=bundle.spec_id,
            spec_digest=bundle.spec_digest,
            spec_document=thaw_json(bundle.spec_document),
            workflow_definition=thaw_json(bundle.workflow_definition),
            config_snapshot=thaw_json(bundle.config_snapshot),
            config_digest=bundle.config_digest,
            policy_digest=bundle.policy_digest,
            resource_pins=bundle.resource_pins,
            created_at=bundle.created_at,
        )

    def get(self, run_id: RunId) -> ExecutionBundle:
        found = self._tables.bundles.get(run_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "execution bundle not found")
        return self._clone(found)

    def add(self, bundle: ExecutionBundle) -> None:
        tables = self._writable()
        if bundle.run_id in tables.bundles:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "execution bundle already exists")
        tables.bundles[bundle.run_id] = self._clone(bundle)


class MemoryRunTaskRepository(_ExecutionTables):
    def get(self, task_id: TaskId) -> RunTask:
        found = self._tables.tasks.get(task_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "run task not found", details={"task_id": str(task_id)})
        return found

    def add_many(self, tasks: Sequence[RunTask], edges: Sequence[RunTaskEdge]) -> None:
        tables = self._writable()
        for task in tasks:
            if task.id in tables.tasks:
                raise Conflict(ErrorCode.ALREADY_EXISTS, "run task already exists")
            tables.tasks[task.id] = task
        for edge in edges:
            tables.edges.setdefault(edge.run_id, []).append(edge)

    def save(self, task: RunTask, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(task.id)
        if current.row_version != expected_version:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"run task version conflict: expected {expected_version}, actual {current.row_version}",
            )
        tables.tasks[task.id] = task

    def list_for_run(self, run_id: RunId) -> tuple[RunTask, ...]:
        rows = [item for item in self._tables.tasks.values() if item.run_id == run_id]
        rows.sort(key=lambda t: (t.position, str(t.id)))
        return tuple(rows)

    def edges_for_run(self, run_id: RunId) -> tuple[RunTaskEdge, ...]:
        return tuple(self._tables.edges.get(run_id, ()))

    def list_stalled(self, *, cutoff: datetime, limit: int = 100) -> tuple[RunTask, ...]:
        in_flight = {
            TaskStatus.ASSIGNED,
            TaskStatus.EXECUTING,
            TaskStatus.CHECKING,
            TaskStatus.REVIEWING,
            TaskStatus.INTEGRATING,
        }
        rows = [
            item
            for item in self._tables.tasks.values()
            if item.status in in_flight
            and item.last_activity_at is not None
            and item.last_activity_at <= cutoff
        ]
        rows.sort(key=lambda t: (t.last_activity_at or cutoff, str(t.id)))
        return tuple(rows[:limit])


class MemoryAttemptRepository(_ExecutionTables):
    def get(self, attempt_id: AttemptId) -> Attempt:
        found = self._tables.attempts.get(attempt_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "attempt not found")
        return found

    def add(self, attempt: Attempt) -> None:
        self._writable().attempts[attempt.id] = attempt

    def save(self, attempt: Attempt) -> None:
        self._writable().attempts[attempt.id] = attempt

    def get_stage(self, stage_id: UUID) -> AttemptStage:
        found = self._tables.stages.get(stage_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "attempt stage not found")
        return found

    def add_stage(self, stage: AttemptStage) -> None:
        tables = self._writable()
        for existing in tables.stages.values():
            if existing.attempt_id == stage.attempt_id and existing.seq == stage.seq:
                raise Conflict(ErrorCode.VERSION_CONFLICT, "duplicate stage seq for attempt")
            if (
                existing.attempt_id == stage.attempt_id
                and existing.state.value == "running"
                and stage.state.value == "running"
            ):
                raise Conflict(ErrorCode.VERSION_CONFLICT, "attempt already has a running stage")
            if stage.decision_id is not None and existing.decision_id == stage.decision_id:
                raise Conflict(ErrorCode.VERSION_CONFLICT, "decision has already been executed")
        tables.stages[stage.id] = stage

    def save_stage(self, stage: AttemptStage) -> None:
        self._writable().stages[stage.id] = stage

    def list_stages(self, attempt_id: AttemptId) -> tuple[AttemptStage, ...]:
        rows = [item for item in self._tables.stages.values() if item.attempt_id == attempt_id]
        rows.sort(key=lambda s: (s.seq, s.started_at, str(s.id)))
        return tuple(rows)

    def list_stages_for_task(self, task_id: TaskId) -> tuple[AttemptStage, ...]:
        rows = [item for item in self._tables.stages.values() if item.task_id == task_id]
        rows.sort(key=lambda s: (s.started_at, s.seq, str(s.id)))
        return tuple(rows)


class MemoryAssignmentRepository(_ExecutionTables):
    def get(self, assignment_id: UUID) -> Assignment:
        found = self._tables.assignments.get(assignment_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "assignment not found")
        return found

    def get_lease(self, assignment_id: UUID) -> AssignmentLease:
        found = self._tables.leases.get(assignment_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "assignment lease not found")
        return found

    def active_for_task(self, task_id: TaskId) -> Assignment | None:
        return next(
            (
                item
                for item in self._tables.assignments.values()
                if item.task_id == task_id and item.state is AssignmentState.ACTIVE
            ),
            None,
        )

    def add(self, assignment: Assignment, lease: AssignmentLease) -> None:
        tables = self._writable()
        if self.active_for_task(assignment.task_id) is not None:
            raise Conflict(ErrorCode.LEASE_LOST, "active assignment already exists for task")
        tables.assignments[assignment.id] = assignment
        tables.leases[lease.assignment_id] = lease

    def save(self, assignment: Assignment, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(assignment.id)
        if current.row_version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "assignment version conflict")
        tables.assignments[assignment.id] = assignment

    def update_lease(self, lease: AssignmentLease) -> None:
        self._writable().leases[lease.assignment_id] = lease

    def expired_leases(
        self, now: datetime, *, limit: int = 100
    ) -> tuple[tuple[Assignment, AssignmentLease], ...]:
        due: list[tuple[Assignment, AssignmentLease]] = []
        for assign in self._tables.assignments.values():
            if assign.state is not AssignmentState.ACTIVE:
                continue
            lease = self._tables.leases.get(assign.id)
            if lease is not None and lease.expires_at <= now:
                due.append((assign, lease))
        due.sort(key=lambda pair: (pair[1].expires_at, str(pair[0].id)))
        return tuple(due[:limit])


class MemoryDecisionRecordRepository(_ExecutionTables):
    def add(self, record: DecisionRecord) -> None:
        self._writable().decisions.append(record)

    def list_for_task(self, task_id: TaskId) -> tuple[DecisionRecord, ...]:
        rows = [item for item in self._tables.decisions if item.task_id == task_id]
        rows.sort(
            key=lambda d: (
                d.resulting_state_version
                if d.resulting_state_version is not None
                else d.expected_state_version,
                d.decided_at,
                str(d.id),
            )
        )
        return tuple(rows)


class MemoryBudgetRepository(_ExecutionTables):
    def get_for_run(self, run_id: RunId) -> BudgetAccount | None:
        return next((item for item in self._tables.budgets.values() if item.run_id == run_id), None)

    def add_account(self, account: BudgetAccount) -> None:
        self._writable().budgets[account.id] = account

    def save_account(self, account: BudgetAccount, *, expected_version: int) -> None:
        tables = self._writable()
        current = tables.budgets.get(account.id)
        if current is None or current.row_version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "budget account version conflict")
        tables.budgets[account.id] = account

    def add_reservation(self, reservation: BudgetReservation) -> None:
        self._writable().reservations[reservation.id] = reservation

    def get_reservation(self, reservation_id: UUID) -> BudgetReservation:
        found = self._tables.reservations.get(reservation_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "budget reservation not found")
        return found

    def list_open_reservations(self, account_id: UUID) -> tuple[BudgetReservation, ...]:
        rows = [
            item
            for item in self._tables.reservations.values()
            if item.account_id == account_id and not item.released
        ]
        rows.sort(key=lambda r: (r.created_at, str(r.id)))
        return tuple(rows)

    def release_reservation(
        self,
        reservation_id: UUID,
        *,
        account_id: UUID,
        run_id: RunId,
        expected_tokens: int | None = None,
        expected_cost_microusd: int | None = None,
    ) -> BudgetReservation:
        tables = self._writable()
        found = tables.reservations.get(reservation_id)
        if found is None or found.account_id != account_id or found.run_id != run_id or found.released:
            raise PreconditionFailed(
                ErrorCode.INVALID_TRANSITION,
                "budget reservation not found, does not belong to account/run, or is already released",
                details={
                    "reservation_id": str(reservation_id),
                    "account_id": str(account_id),
                    "run_id": str(run_id),
                },
            )
        if expected_tokens is not None and found.tokens != expected_tokens:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "released_tokens does not match reservation tokens",
                details={"expected": found.tokens, "actual": expected_tokens},
            )
        if expected_cost_microusd is not None and found.cost_microusd != expected_cost_microusd:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "released_cost_microusd does not match reservation cost_microusd",
                details={"expected": found.cost_microusd, "actual": expected_cost_microusd},
            )
        released = replace(found, released=True)
        tables.reservations[reservation_id] = released
        return released


class MemoryInboxRepository(_ExecutionTables):
    def get_request(self, request_id: UUID) -> DecisionRequest:
        found = self._tables.inbox_requests.get(request_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "decision request not found")
        return found

    def add_request(self, request: DecisionRequest) -> None:
        self._writable().inbox_requests[request.id] = request

    def save_request(self, request: DecisionRequest, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get_request(request.id)
        if current.row_version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "decision request version conflict")
        tables.inbox_requests[request.id] = request

    def add_answer(self, answer: DecisionAnswer) -> None:
        self._writable().inbox_answers.append(answer)

    def get_answer_for_request(self, request_id: UUID) -> DecisionAnswer | None:
        for answer in reversed(self._tables.inbox_answers):
            if answer.request_id == request_id:
                return answer
        return None

    def list_open_for_run(self, run_id: RunId) -> tuple[DecisionRequest, ...]:
        rows = [
            item
            for item in self._tables.inbox_requests.values()
            if item.run_id == run_id and item.status is DecisionRequestStatus.OPEN
        ]
        rows.sort(key=lambda r: (r.created_at, str(r.id)))
        return tuple(rows)


class MemoryReviewRepository(_ExecutionTables):
    def add_request(self, record: ReviewRequestRecord) -> None:
        self._writable().review_requests[record.run_id] = record

    def get_request_by_run(self, run_id: RunId) -> ReviewRequestRecord | None:
        return self._tables.review_requests.get(run_id)

    def add_review(self, record: ReviewRecord) -> None:
        self._writable().reviews.append(record)

    def list_for_task(self, task_id: TaskId) -> tuple[ReviewRecord, ...]:
        rows = [item for item in self._tables.reviews if item.task_id == task_id]
        rows.sort(key=lambda r: (r.recorded_at, str(r.id)))
        return tuple(rows)

    def list_for_run(self, run_id: RunId) -> tuple[ReviewRecord, ...]:
        rows = [item for item in self._tables.reviews if item.run_id == run_id]
        rows.sort(key=lambda r: (r.recorded_at, str(r.id)))
        return tuple(rows)


class MemoryCarryForwardRepository(_ExecutionTables):
    def add(self, record: CarryForwardRecord) -> None:
        self._writable().carry_forwards.append(record)

    def list_for_run(self, target_run_id: RunId) -> tuple[CarryForwardRecord, ...]:
        return tuple(item for item in self._tables.carry_forwards if item.target_run_id == target_run_id)


class MemoryPlanAcceptanceRepository(_ExecutionTables):
    def add(self, record: PlanAcceptanceRecord) -> None:
        self._writable().acceptances.append(record)

    def latest_for_run(self, run_id: RunId) -> PlanAcceptanceRecord | None:
        rows = [item for item in self._tables.acceptances if item.run_id == run_id]
        return rows[-1] if rows else None

    def latest_for_plan(self, plan_id: PlanId) -> PlanAcceptanceRecord | None:
        rows = [item for item in self._tables.acceptances if item.plan_id == plan_id]
        return rows[-1] if rows else None


class MemoryCheckExecutionRepository(_ExecutionTables):
    def add(self, record: CheckExecution) -> None:
        self._writable().check_executions.append(record)

    def list_for_task(self, task_id: TaskId) -> tuple[CheckExecution, ...]:
        rows = [item for item in self._tables.check_executions if item.task_id == task_id]
        rows.sort(key=lambda r: (r.recorded_at, str(r.id)))
        return tuple(rows)

    def list_for_run(self, run_id: RunId) -> tuple[CheckExecution, ...]:
        rows = [item for item in self._tables.check_executions if item.run_id == run_id]
        rows.sort(key=lambda r: (r.recorded_at, str(r.id)))
        return tuple(rows)


EXECUTION_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        RunRepository: MemoryRunRepository,
        ExecutionBundleRepository: MemoryExecutionBundleRepository,
        RunTaskRepository: MemoryRunTaskRepository,
        AttemptRepository: MemoryAttemptRepository,
        AssignmentRepository: MemoryAssignmentRepository,
        DecisionRecordRepository: MemoryDecisionRecordRepository,
        BudgetRepository: MemoryBudgetRepository,
        InboxRepository: MemoryInboxRepository,
        ReviewRepository: MemoryReviewRepository,
        CarryForwardRepository: MemoryCarryForwardRepository,
        CheckExecutionRepository: MemoryCheckExecutionRepository,
        PlanAcceptanceRepository: MemoryPlanAcceptanceRepository,
    }
)
