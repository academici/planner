"""Server-side registry of hosts, reported runtime installations, and project runtime policies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.ids import HostId, ProjectId, WorkspaceId

from .capability import Capability
from .catalog import RouteConfig, RouteKey, RuntimeInstallation

__all__ = [
    "AUTH_STATES",
    "HostModelAvailability",
    "HostRuntimeRecord",
    "ProjectRuntimePolicy",
]

AUTH_STATES: Final = frozenset({"ok", "expired", "missing", "unknown"})


@dataclass(frozen=True, slots=True)
class HostRuntimeRecord:
    """One runtime installation reported by a host to the planner server."""

    workspace_id: WorkspaceId
    host_id: HostId
    runtime_id: str
    adapter_version: str
    auth_state: str
    binary_version: str | None
    reported_at: datetime
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.runtime_id.strip():
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "runtime_id must be non-empty")
        if self.auth_state not in AUTH_STATES:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"invalid auth_state: {self.auth_state!r}",
                details={"field": "auth_state"},
            )

    def to_installation(self) -> RuntimeInstallation:
        return RuntimeInstallation(
            host_id=str(self.host_id),
            runtime_id=self.runtime_id,
            auth_state=self.auth_state,
            adapter_version=self.adapter_version,
        )


@dataclass(frozen=True, slots=True)
class HostModelAvailability:
    """Host-level offered route availability (used as input to ``orch_native.route_role``)."""

    workspace_id: WorkspaceId
    host_id: HostId
    runtime_id: str
    model_id: str
    effort: str
    available: bool
    observed_at: datetime

    def to_route_key(self) -> RouteKey:
        return RouteKey(runtime_id=self.runtime_id, model_id=self.model_id, effort=self.effort)


@dataclass(frozen=True, slots=True)
class ProjectRuntimePolicy:
    """Project-level allowed runtimes, required capabilities, and isolation constraints."""

    workspace_id: WorkspaceId
    project_id: ProjectId
    allowed_runtimes: tuple[str, ...]
    preferred_runtimes: tuple[str, ...]
    required_capabilities: frozenset[Capability]
    config_isolation_required: bool = True
    degraded_allow: tuple[str, ...] = ()
    unknown_model: str = "warn"
    row_version: int = 1
    updated_at: datetime | None = None

    def to_route_config(self) -> RouteConfig:
        return RouteConfig(
            allowed=self.allowed_runtimes,
            preference=self.preferred_runtimes or self.allowed_runtimes,
            degraded_allow=self.degraded_allow,
            config_isolation_required=self.config_isolation_required,
            unknown_model=self.unknown_model,
        )
