"""Domain events of the runtimes module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, override
from uuid import UUID

from planner.kernel.events import DomainEvent
from planner.kernel.ids import HostId, WorkspaceId
from planner.kernel.json_types import JsonObject

__all__ = [
    "EVENT_TYPES",
    "CapabilityVerificationRecorded",
    "HostRuntimesRecorded",
]

EVENT_TYPES = (
    "urn:planner:runtimes:event:host-runtimes-recorded:v1",
    "urn:planner:runtimes:event:capability-verification-recorded:v1",
)


@dataclass(frozen=True, slots=True)
class HostRuntimesRecorded(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:runtimes:event:host-runtimes-recorded:v1"
    stream_kind: ClassVar[str] = "host"

    workspace_id: WorkspaceId
    host_id: HostId
    runtime_ids: tuple[str, ...]

    @override
    def stream_id(self) -> UUID:
        return self.host_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "host_id": str(self.host_id),
            "runtime_ids": list(self.runtime_ids),
        }


@dataclass(frozen=True, slots=True)
class CapabilityVerificationRecorded(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:runtimes:event:capability-verification-recorded:v1"
    stream_kind: ClassVar[str] = "runtime"

    verification_id: UUID
    workspace_id: WorkspaceId
    host_id: HostId
    runtime_id: str
    capability: str
    status: str

    @override
    def stream_id(self) -> UUID:
        return self.verification_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "verification_id": str(self.verification_id),
            "host_id": str(self.host_id),
            "runtime_id": self.runtime_id,
            "capability": self.capability,
            "status": self.status,
        }
