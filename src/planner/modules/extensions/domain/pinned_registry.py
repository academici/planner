"""Lightweight pinned resource registry by digest and version (no skill catalog manager)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import NewType, cast
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, NotFound, ValidationFailed
from planner.kernel.ids import PrincipalId, ScopeId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.extensions.domain.keys import ResourceKey, SemVer, is_digest, parse_resource_key
from planner.modules.extensions.domain.kinds import ResourceKind

__all__ = [
    "PinnedResource",
    "PinnedResourceId",
    "PinnedResourceRegistry",
]

PinnedResourceId = NewType("PinnedResourceId", UUID)


@dataclass(frozen=True, slots=True)
class PinnedResource:
    """Immutable record pinning ``(scope_id, kind, key, version)`` to a content ``digest``."""

    id: PinnedResourceId
    scope_id: ScopeId
    kind: ResourceKind
    key: ResourceKey
    version: SemVer
    digest: str
    manifest: Mapping[str, object]
    pinned_by: PrincipalId
    pinned_at: datetime

    def __post_init__(self) -> None:
        parse_resource_key(self.key, prompt_block=self.kind is ResourceKind.PROMPT_BLOCK)
        if not is_digest(self.digest):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "pinned resource digest must be sha256:<64 hex>",
                details={"field": "digest", "key": self.key},
            )
        object.__setattr__(self, "manifest", MappingProxyType(dict(self.manifest)))

    def to_json(self) -> JsonObject:
        return {
            "id": str(self.id),
            "scope_id": str(self.scope_id),
            "kind": self.kind.value,
            "key": self.key,
            "version": str(self.version),
            "digest": self.digest,
            "manifest": cast("JsonValue", dict(self.manifest)),
            "pinned_by": str(self.pinned_by),
            "pinned_at": self.pinned_at.isoformat(),
        }


class PinnedResourceRegistry:
    """In-memory pure index of pinned resources enforcing version/digest immutability."""

    def __init__(self, entries: tuple[PinnedResource, ...] = ()) -> None:
        self._by_key: dict[tuple[ScopeId, ResourceKind, ResourceKey, str], PinnedResource] = {}
        for entry in entries:
            self.register(entry)

    def register(self, entry: PinnedResource) -> PinnedResource:
        """Pin ``entry``; rejects conflicting digest for the same ``(scope_id, kind, key, version)``."""
        slot = (entry.scope_id, entry.kind, entry.key, str(entry.version))
        existing = self._by_key.get(slot)
        if existing is not None:
            if existing.digest != entry.digest:
                raise Conflict(
                    ErrorCode.EXTENSION_DIGEST_CONFLICT,
                    f"resource {entry.kind.value}:{entry.key}@{entry.version} has a digest conflict",
                    details={
                        "kind": entry.kind.value,
                        "key": entry.key,
                        "version": str(entry.version),
                        "existing_digest": existing.digest,
                        "requested_digest": entry.digest,
                    },
                )
            return existing
        self._by_key[slot] = entry
        return entry

    def resolve(
        self,
        scope_id: ScopeId,
        kind: ResourceKind,
        key: ResourceKey,
        *,
        version: SemVer | None = None,
        digest: str | None = None,
    ) -> PinnedResource:
        """Resolve the pinned resource matching ``(scope_id, kind, key)`` and optional version/digest."""
        candidates = [
            entry
            for (s_id, r_kind, r_key, _), entry in self._by_key.items()
            if s_id == scope_id and r_kind is kind and r_key == key
        ]
        if version is not None:
            candidates = [entry for entry in candidates if entry.version == version]
        if digest is not None:
            if not is_digest(digest):
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "digest must be sha256:<64 hex>",
                    details={"field": "digest"},
                )
            candidates = [entry for entry in candidates if entry.digest == digest]
        if not candidates:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "pinned resource not found",
                details={"kind": kind.value, "key": key},
            )
        return max(candidates, key=lambda item: item.version)

    def list_for_scope(
        self, scope_id: ScopeId, *, kind: ResourceKind | None = None
    ) -> tuple[PinnedResource, ...]:
        items = [
            entry
            for (s_id, r_kind, _, _), entry in self._by_key.items()
            if s_id == scope_id and (kind is None or r_kind is kind)
        ]
        items.sort(key=lambda item: (item.kind.value, item.key, item.version))
        return tuple(items)
