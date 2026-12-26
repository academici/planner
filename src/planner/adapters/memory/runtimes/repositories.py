"""In-memory runtimes repository adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    InternalError,
)
from planner.kernel.ids import (
    HostId,
    ProjectId,
    WorkspaceId,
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
