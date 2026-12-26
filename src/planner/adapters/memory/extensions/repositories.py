"""In-memory extensions repository adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import InternalError, NotFound
from planner.kernel.ids import (
    PrincipalId,
    ResourceVersionId,
    ScopeId,
)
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
from planner.modules.extensions.ports import (
    PackRepository,
    PinnedResourceRepository,
    QuarantineRepository,
    ResourceRepository,
)


@dataclass
class _ExtensionsTables:
    packs: dict[PackId, Pack] = field(default_factory=dict[PackId, Pack])
    pack_versions: dict[PackVersionId, PackVersion] = field(default_factory=dict[PackVersionId, PackVersion])
    resources: dict[tuple[ResourceKind, ResourceKey], Resource] = field(
        default_factory=dict[tuple[ResourceKind, ResourceKey], Resource]
    )
    resource_versions: dict[ResourceVersionId, ResourceVersion] = field(
        default_factory=dict[ResourceVersionId, ResourceVersion]
    )
    resource_bodies: dict[ResourceVersionId, dict[str, bytes]] = field(
        default_factory=dict[ResourceVersionId, dict[str, bytes]]
    )
    quarantined: dict[ResourceVersionId, QuarantineEntry] = field(
        default_factory=dict[ResourceVersionId, QuarantineEntry]
    )
    pinned: dict[tuple[ScopeId, ResourceKind, ResourceKey, SemVer], PinnedResource] = field(
        default_factory=dict[tuple[ScopeId, ResourceKind, ResourceKey, SemVer], PinnedResource]
    )


def _extensions_tables(state: MemoryBackendState) -> _ExtensionsTables:
    found = state.modules.get("extensions")
    if found is None:
        found = _ExtensionsTables()
        state.modules["extensions"] = found
    if not isinstance(found, _ExtensionsTables):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "extensions memory state is malformed")
    return found


class _MemoryPackRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def lock_registry(self) -> None:
        return None

    def get(self, pack_id: PackId) -> Pack:
        found = self._tables.packs.get(pack_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Pack not found", details={"pack_id": str(pack_id)})
        return deepcopy(found)

    def find_by_slug(self, slug: PackSlug) -> Pack | None:
        for pack in self._tables.packs.values():
            if pack.slug == slug:
                return deepcopy(pack)
        return None

    def add(self, pack: Pack) -> None:
        self._tables.packs[pack.id] = deepcopy(pack)

    def get_version(self, version_id: PackVersionId) -> PackVersion:
        found = self._tables.pack_versions.get(version_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Pack version not found")
        return deepcopy(found)

    def find_version(self, pack_id: PackId, version: SemVer) -> PackVersion | None:
        for pv in self._tables.pack_versions.values():
            if pv.pack_id == pack_id and pv.version == version:
                return deepcopy(pv)
        return None

    def list_versions(
        self, pack_id: PackId | None = None, *, state: PackState | None = None
    ) -> tuple[PackVersionSummary, ...]:
        items: list[PackVersionSummary] = []
        for pv in self._tables.pack_versions.values():
            if pack_id is not None and pv.pack_id != pack_id:
                continue
            if state is not None and pv.state is not state:
                continue
            pack = self._tables.packs.get(pv.pack_id)
            if pack is None:
                continue
            items.append(
                PackVersionSummary(
                    version_id=pv.id,
                    pack_id=pv.pack_id,
                    slug=pack.slug,
                    title=pack.title,
                    trust=pack.trust,
                    version=pv.version,
                    digest=pv.digest,
                    priority=pv.manifest.priority,
                    state=pv.state,
                    installed_at=pv.installed_at,
                )
            )
        return tuple(items)

    def add_version(self, version: PackVersion) -> None:
        self._tables.pack_versions[version.id] = deepcopy(version)

    def set_version_state(self, version_id: PackVersionId, state: PackState) -> None:
        found = self._tables.pack_versions.get(version_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Pack version not found")
        self._tables.pack_versions[version_id] = replace(found, state=state)


class _MemoryResourceRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def find(self, kind: ResourceKind, key: ResourceKey) -> Resource | None:
        found = self._tables.resources.get((kind, key))
        return None if found is None else deepcopy(found)

    def add(self, resource: Resource) -> None:
        self._tables.resources[(resource.kind, resource.key)] = deepcopy(resource)

    def add_version(self, version: ResourceVersion, file_bodies: Mapping[str, bytes]) -> None:
        self._tables.resource_versions[version.id] = deepcopy(version)
        self._tables.resource_bodies[version.id] = dict(file_bodies)

    def get_version(
        self, version_id: ResourceVersionId, *, include_bodies: bool = False
    ) -> ResourceVersionWithBodies:
        found = self._tables.resource_versions.get(version_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Resource version not found")
        bodies = dict(self._tables.resource_bodies.get(version_id, {})) if include_bodies else None
        return ResourceVersionWithBodies(version=deepcopy(found), bodies=bodies)

    def versions_of(
        self, kind: ResourceKind, key: ResourceKey, pack_version_ids: Sequence[PackVersionId]
    ) -> tuple[ResourceVersionSummary, ...]:
        allowed = set(pack_version_ids)
        return tuple(
            ResourceVersionSummary(
                id=rv.id,
                kind=rv.kind,
                key=rv.key,
                pack_version_id=rv.pack_version_id,
                version=rv.version,
                digest=rv.digest,
                verdict=rv.compat.verdict,
            )
            for rv in self._tables.resource_versions.values()
            if rv.kind is kind and rv.key == key and rv.pack_version_id in allowed
        )

    def list_in_pack_versions(
        self, pack_version_ids: Sequence[PackVersionId], *, kind: ResourceKind | None
    ) -> tuple[ResourceVersionSummary, ...]:
        allowed = set(pack_version_ids)
        return tuple(
            ResourceVersionSummary(
                id=rv.id,
                kind=rv.kind,
                key=rv.key,
                pack_version_id=rv.pack_version_id,
                version=rv.version,
                digest=rv.digest,
                verdict=rv.compat.verdict,
            )
            for rv in self._tables.resource_versions.values()
            if rv.pack_version_id in allowed and (kind is None or rv.kind is kind)
        )

    def owner_trust(self, kind: ResourceKind, key: ResourceKey) -> PackTrust | None:
        res = self._tables.resources.get((kind, key))
        if res is None:
            return None
        pack = self._tables.packs.get(res.first_pack_id)
        return None if pack is None else pack.trust


class _MemoryQuarantineRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def quarantined_ids(self, version_ids: Sequence[ResourceVersionId]) -> frozenset[ResourceVersionId]:
        wanted = set(version_ids)
        return frozenset(vid for vid in wanted if vid in self._tables.quarantined)

    def add(self, entry: QuarantineEntry) -> None:
        self._tables.quarantined[entry.version_id] = deepcopy(entry)

    def release(self, version_id: ResourceVersionId, *, by: PrincipalId, reason: str, at: datetime) -> None:
        del by, reason, at
        self._tables.quarantined.pop(version_id, None)


class _MemoryPinnedResourceRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def pin(self, entry: PinnedResource) -> PinnedResource:
        self._tables.pinned[(entry.scope_id, entry.kind, entry.key, entry.version)] = entry
        return entry

    def find(
        self,
        scope_id: ScopeId,
        kind: ResourceKind,
        key: ResourceKey,
        *,
        version: SemVer | None = None,
        digest: str | None = None,
    ) -> PinnedResource | None:
        for entry in self._tables.pinned.values():
            if entry.scope_id != scope_id or entry.kind is not kind or entry.key != key:
                continue
            if version is not None and entry.version != version:
                continue
            if digest is not None and entry.digest != digest:
                continue
            return entry
        return None

    def list_for_scope(
        self, scope_id: ScopeId, *, kind: ResourceKind | None = None
    ) -> tuple[PinnedResource, ...]:
        return tuple(
            entry
            for entry in self._tables.pinned.values()
            if entry.scope_id == scope_id and (kind is None or entry.kind is kind)
        )


EXTENSIONS_MEMORY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        PackRepository: _MemoryPackRepository,
        ResourceRepository: _MemoryResourceRepository,
        QuarantineRepository: _MemoryQuarantineRepository,
        PinnedResourceRepository: _MemoryPinnedResourceRepository,
    }
)
