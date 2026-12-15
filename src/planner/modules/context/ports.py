"""Repository ports of the context module."""

from __future__ import annotations

from typing import Protocol

from planner.kernel.ids import ContextManifestId, RunId, TaskId
from planner.kernel.ports_uow import repository_port
from planner.modules.context.domain.manifest import StoredContextManifest

__all__ = ["ContextManifestRepository"]


@repository_port
class ContextManifestRepository(Protocol):
    def get(self, manifest_id: ContextManifestId) -> StoredContextManifest: ...
    def add(self, manifest: StoredContextManifest) -> None: ...
    def save_finalized(self, manifest: StoredContextManifest, *, expected_version: int) -> None: ...
    def list_for_run(self, run_id: RunId) -> tuple[StoredContextManifest, ...]: ...
    def latest_for_task(self, task_id: TaskId) -> StoredContextManifest | None: ...
