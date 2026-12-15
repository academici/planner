"""Ports of the lightweight extensions module (no skill catalog manager or client installer)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from planner.kernel.ports_uow import repository_port

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from planner.kernel.ids import PrincipalId, ResourceVersionId, ScopeId
    from planner.modules.extensions.domain.keys import PackId, PackSlug, PackVersionId, ResourceKey, SemVer
    from planner.modules.extensions.domain.kinds import ResourceKind
    from planner.modules.extensions.domain.pack import (
        Pack,
        PackState,
        PackTrust,
        PackVersion,
        PackVersionSummary,
    )
    from planner.modules.extensions.domain.pinned_registry import PinnedResource
    from planner.modules.extensions.domain.quarantine import QuarantineEntry
    from planner.modules.extensions.domain.resource import (
        Resource,
        ResourceVersion,
        ResourceVersionSummary,
        ResourceVersionWithBodies,
    )

__all__ = [
    "PackRepository",
    "PinnedResourceRepository",
    "QuarantineRepository",
    "ResourceRepository",
]


@repository_port
class PackRepository(Protocol):
    def lock_registry(self) -> None: ...
    def get(self, pack_id: PackId) -> Pack: ...
    def find_by_slug(self, slug: PackSlug) -> Pack | None: ...
    def add(self, pack: Pack) -> None: ...
    def get_version(self, version_id: PackVersionId) -> PackVersion: ...
    def find_version(self, pack_id: PackId, version: SemVer) -> PackVersion | None: ...
    def list_versions(
        self, pack_id: PackId | None = None, *, state: PackState | None = None
    ) -> tuple[PackVersionSummary, ...]: ...
    def add_version(self, version: PackVersion) -> None: ...
    def set_version_state(self, version_id: PackVersionId, state: PackState) -> None: ...


@repository_port
class ResourceRepository(Protocol):
    def find(self, kind: ResourceKind, key: ResourceKey) -> Resource | None: ...
    def add(self, resource: Resource) -> None: ...
    def add_version(self, version: ResourceVersion, file_bodies: Mapping[str, bytes]) -> None: ...
    def get_version(
        self, version_id: ResourceVersionId, *, include_bodies: bool = False
    ) -> ResourceVersionWithBodies: ...
    def versions_of(
        self, kind: ResourceKind, key: ResourceKey, pack_version_ids: Sequence[PackVersionId]
    ) -> tuple[ResourceVersionSummary, ...]: ...
    def list_in_pack_versions(
        self, pack_version_ids: Sequence[PackVersionId], *, kind: ResourceKind | None
    ) -> tuple[ResourceVersionSummary, ...]: ...
    def owner_trust(self, kind: ResourceKind, key: ResourceKey) -> PackTrust | None: ...


@repository_port
class QuarantineRepository(Protocol):
    def quarantined_ids(self, version_ids: Sequence[ResourceVersionId]) -> frozenset[ResourceVersionId]: ...
    def add(self, entry: QuarantineEntry) -> None: ...
    def release(
        self, version_id: ResourceVersionId, *, by: PrincipalId, reason: str, at: datetime
    ) -> None: ...


@repository_port
class PinnedResourceRepository(Protocol):
    """Repository for pinned extension resources keyed by ``(scope_id, kind, key, version, digest)``."""

    def pin(self, entry: PinnedResource) -> PinnedResource: ...
    def find(
        self,
        scope_id: ScopeId,
        kind: ResourceKind,
        key: ResourceKey,
        *,
        version: SemVer | None = None,
        digest: str | None = None,
    ) -> PinnedResource | None: ...
    def list_for_scope(
        self, scope_id: ScopeId, *, kind: ResourceKind | None = None
    ) -> tuple[PinnedResource, ...]: ...
