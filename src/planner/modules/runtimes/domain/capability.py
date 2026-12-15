"""Runtime capability declarations and verification records (pure DTOs, no local probing)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from planner.kernel.ids import HostId, WorkspaceId

__all__ = [
    "Capability",
    "CapabilityStatus",
    "CapabilityVerificationRecord",
    "RuntimeCapabilities",
    "SelfLoad",
    "SelfLoadKind",
    "SelfLoadView",
]


class Capability(StrEnum):
    HEADLESS_EXECUTION = "headless_execution"
    STRUCTURED_RESULT = "structured_result"
    STREAM_EVENTS = "stream_events"
    SESSION_RESUME = "session_resume"
    TOOL_INTERCEPTION = "tool_interception"
    RELIABLE_CANCELLATION = "reliable_cancellation"
    USAGE_REPORTING = "usage_reporting"
    WORKSPACE_BINDING = "workspace_binding"
    NATIVE_SUBAGENTS = "native_subagents"
    MCP_SUPPORT = "mcp_support"
    PERMISSION_FLAGS = "permission_flags"
    SANDBOX_NATIVE = "sandbox_native"
    EFFORT_CONTROL = "effort_control"
    MODEL_SELECTION = "model_selection"
    CONFIG_ISOLATION = "config_isolation"


class CapabilityStatus(StrEnum):
    NATIVE = "native"
    ADAPTED = "adapted"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class SelfLoadKind(StrEnum):
    USER_CONFIG = "user_config"
    PLUGINS = "plugins"
    SKILLS = "skills"
    PROJECT_INSTRUCTIONS = "project_instructions"
    PROJECT_SETTINGS = "project_settings"


@dataclass(frozen=True, slots=True)
class SelfLoad:
    kind: SelfLoadKind
    locator: str
    files: tuple[str, ...]
    when: str
    suppressed_by: str
    note: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "locator": self.locator,
            "files": list(self.files),
            "when": self.when,
            "suppressed_by": self.suppressed_by,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class SelfLoadView:
    kind: SelfLoadKind
    locator: str
    when: str
    active: bool
    reason: str


@dataclass(frozen=True, slots=True)
class RuntimeCapabilities:
    runtime_id: str
    adapter_version: str
    records: Mapping[Capability, CapabilityStatus]
    self_loads: tuple[SelfLoad, ...] = ()
    read_only_network: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "records", dict(self.records))

    def status(self, cap: Capability) -> CapabilityStatus:
        return self.records.get(cap, CapabilityStatus.UNKNOWN)

    def supports(self, cap: Capability) -> bool:
        return self.status(cap) in {CapabilityStatus.NATIVE, CapabilityStatus.ADAPTED}

    def to_wire(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "adapter_version": self.adapter_version,
            "records": {cap.value: status.value for cap, status in self.records.items()},
            "self_loads": [item.to_wire() for item in self.self_loads],
            "read_only_network": self.read_only_network,
        }


@dataclass(frozen=True, slots=True)
class CapabilityVerificationRecord:
    """Server-persisted verification record reported by a host/worker."""

    id: UUID
    workspace_id: WorkspaceId
    host_id: HostId
    runtime_id: str
    adapter_version: str
    capability: Capability
    status: CapabilityStatus
    verified_at: datetime
    evidence_digest: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict[str, Any])

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", dict(self.details))
