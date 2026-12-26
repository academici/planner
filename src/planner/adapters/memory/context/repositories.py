"""In-memory context repository adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    InternalError,
    NotFound,
)
from planner.kernel.ids import (
    ContextManifestId,
    RunId,
    TaskId,
)
from planner.modules.context.domain.manifest import StoredContextManifest
from planner.modules.context.ports import ContextManifestRepository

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
