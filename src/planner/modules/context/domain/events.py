"""Domain events of the context module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, override
from uuid import UUID

from planner.kernel.events import DomainEvent
from planner.kernel.ids import ContextManifestId, ProjectId, WorkspaceId
from planner.kernel.json_types import JsonObject

__all__ = [
    "EVENT_TYPES",
    "ContextDraftAssembled",
    "ContextManifestFinalized",
]

EVENT_TYPES = (
    "urn:planner:context:event:draft-assembled:v1",
    "urn:planner:context:event:manifest-finalized:v1",
)


@dataclass(frozen=True, slots=True)
class ContextDraftAssembled(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:context:event:draft-assembled:v1"
    stream_kind: ClassVar[str] = "run"

    manifest_id: ContextManifestId
    workspace_id: WorkspaceId
    project_id: ProjectId
    draft_digest: str
    estimator_id: str

    @override
    def stream_id(self) -> UUID:
        return self.manifest_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "manifest_id": str(self.manifest_id),
            "project_id": str(self.project_id),
            "draft_digest": self.draft_digest,
            "estimator_id": self.estimator_id,
        }


@dataclass(frozen=True, slots=True)
class ContextManifestFinalized(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:context:event:manifest-finalized:v1"
    stream_kind: ClassVar[str] = "run"

    manifest_id: ContextManifestId
    workspace_id: WorkspaceId
    project_id: ProjectId
    finalization_digest: str
    prompt_digest: str

    @override
    def stream_id(self) -> UUID:
        return self.manifest_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "manifest_id": str(self.manifest_id),
            "project_id": str(self.project_id),
            "finalization_digest": self.finalization_digest,
            "prompt_digest": self.prompt_digest,
        }
