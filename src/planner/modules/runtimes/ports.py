"""Repository ports of the runtimes module."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from planner.kernel.ids import HostId, ProjectId, WorkspaceId
from planner.kernel.ports_uow import repository_port
from planner.modules.runtimes.domain.capability import CapabilityVerificationRecord
from planner.modules.runtimes.domain.catalog import ModelCatalog
from planner.modules.runtimes.domain.host_registry import (
    HostModelAvailability,
    HostRuntimeRecord,
    ProjectRuntimePolicy,
)

__all__ = [
    "CapabilityVerificationRepository",
    "HostRuntimeRepository",
    "ModelCatalogRepository",
    "ProjectRuntimePolicyRepository",
]


@repository_port
class HostRuntimeRepository(Protocol):
    def upsert_many(self, records: Sequence[HostRuntimeRecord]) -> None: ...
    def for_host(self, workspace_id: WorkspaceId, host_id: HostId) -> tuple[HostRuntimeRecord, ...]: ...
    def list_workspace(self, workspace_id: WorkspaceId) -> tuple[HostRuntimeRecord, ...]: ...
    def set_model_availability(self, records: Sequence[HostModelAvailability]) -> None: ...
    def model_availability_for_host(
        self, workspace_id: WorkspaceId, host_id: HostId
    ) -> tuple[HostModelAvailability, ...]: ...


@repository_port
class CapabilityVerificationRepository(Protocol):
    def record(self, item: CapabilityVerificationRecord) -> None: ...
    def for_host_runtime(
        self,
        workspace_id: WorkspaceId,
        host_id: HostId,
        runtime_id: str,
        *,
        adapter_version: str | None = None,
    ) -> tuple[CapabilityVerificationRecord, ...]: ...


@repository_port
class ModelCatalogRepository(Protocol):
    def get_active(self, workspace_id: WorkspaceId) -> ModelCatalog | None: ...
    def save_active(self, workspace_id: WorkspaceId, catalog: ModelCatalog) -> None: ...


@repository_port
class ProjectRuntimePolicyRepository(Protocol):
    def get(self, project_id: ProjectId) -> ProjectRuntimePolicy | None: ...
    def save(self, policy: ProjectRuntimePolicy) -> None: ...
