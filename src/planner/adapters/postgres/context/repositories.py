"""PostgreSQL ``ContextManifestRepository`` targeting ``planner_context.context_manifests``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

import psycopg

from planner.adapters.postgres.core.errors import translated_cursor
from planner.adapters.postgres.core.jsonb import require_aware, to_jsonb
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, NotFound
from planner.kernel.ids import (
    AttemptId,
    ContextManifestId,
    FileVersionId,
    PlanId,
    ProjectId,
    RevisionId,
    RunId,
    TaskId,
    WorkspaceId,
)
from planner.modules.context.domain.manifest import ManifestState, StoredContextManifest

__all__ = ["PostgresContextManifestRepository"]

_COLUMNS: Final = """
SELECT id, workspace_id, project_id, plan_id, revision_id, run_id, task_id, attempt_id,
       state, draft_digest, estimator_id, assembler_version, total_limit,
       manifest_document, block_texts, host_rows, finalization_digest, prompt_digest,
       prompt_file_version_id, created_at, finalized_at, row_version
  FROM planner_context.context_manifests
"""

_GET: Final = _COLUMNS + " WHERE id = %s"
_LIST_FOR_RUN: Final = _COLUMNS + " WHERE run_id = %s ORDER BY created_at, id"
_LATEST_FOR_TASK: Final = _COLUMNS + " WHERE task_id = %s ORDER BY created_at DESC, id DESC LIMIT 1"

_INSERT: Final = """
INSERT INTO planner_context.context_manifests
    (id, workspace_id, project_id, plan_id, revision_id, run_id, task_id, attempt_id,
     state, draft_digest, estimator_id, assembler_version, total_limit,
     manifest_document, block_texts, host_rows, finalization_digest, prompt_digest,
     prompt_file_version_id, created_at, finalized_at, row_version)
VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
    COALESCE(%s, now()), %s, %s
)
"""

_UPDATE_FINALIZED: Final = """
UPDATE planner_context.context_manifests
   SET state = %s,
       manifest_document = %s,
       host_rows = %s,
       finalization_digest = %s,
       prompt_digest = %s,
       prompt_file_version_id = %s,
       finalized_at = %s,
       row_version = %s
 WHERE id = %s AND row_version = %s
 RETURNING id
"""


def _row_to_manifest(row: tuple[Any, ...]) -> StoredContextManifest:
    host_rows_raw = cast("Sequence[Mapping[str, Any]]", row[15] or ())
    return StoredContextManifest(
        id=ContextManifestId(cast("UUID", row[0])),
        workspace_id=WorkspaceId(cast("UUID", row[1])),
        project_id=ProjectId(cast("UUID", row[2])),
        plan_id=None if row[3] is None else PlanId(cast("UUID", row[3])),
        revision_id=None if row[4] is None else RevisionId(cast("UUID", row[4])),
        run_id=None if row[5] is None else RunId(cast("UUID", row[5])),
        task_id=None if row[6] is None else TaskId(cast("UUID", row[6])),
        attempt_id=None if row[7] is None else AttemptId(cast("UUID", row[7])),
        state=ManifestState(cast("str", row[8])),
        draft_digest=cast("str", row[9]),
        estimator_id=cast("str", row[10]),
        assembler_version=int(row[11]),
        total_limit=int(row[12]),
        manifest_document=cast("Mapping[str, Any]", row[13]),
        block_texts=cast("Mapping[str, str]", row[14] or {}),
        host_rows=tuple(dict(item) for item in host_rows_raw),
        finalization_digest=cast("str | None", row[16]),
        prompt_digest=cast("str | None", row[17]),
        prompt_file_version_id=None if row[18] is None else FileVersionId(cast("UUID", row[18])),
        created_at=cast("datetime | None", row[19]),
        finalized_at=cast("datetime | None", row[20]),
        row_version=int(row[21]),
    )


class PostgresContextManifestRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, manifest_id: ContextManifestId) -> StoredContextManifest:
        with translated_cursor(self._conn) as cur:
            cur.execute(_GET, (manifest_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND,
                    "context manifest not found",
                    details={"kind": "context_manifest", "ref": str(manifest_id)},
                )
            return _row_to_manifest(row)

    def add(self, manifest: StoredContextManifest) -> None:
        raw_blocks = manifest.manifest_document.get("blocks", ())
        disallowed = {
            str(entry["block_ref"])
            for entry in cast("Sequence[Mapping[str, Any]]", raw_blocks)
            if entry.get("content_stored") is False and "block_ref" in entry
        }
        safe_texts = {k: v for k, v in manifest.block_texts.items() if k not in disallowed}
        with translated_cursor(self._conn) as cur:
            cur.execute(
                _INSERT,
                (
                    manifest.id,
                    manifest.workspace_id,
                    manifest.project_id,
                    manifest.plan_id,
                    manifest.revision_id,
                    manifest.run_id,
                    manifest.task_id,
                    manifest.attempt_id,
                    manifest.state.value,
                    manifest.draft_digest,
                    manifest.estimator_id,
                    manifest.assembler_version,
                    manifest.total_limit,
                    to_jsonb(dict(manifest.manifest_document)),
                    to_jsonb(safe_texts),
                    to_jsonb([dict(item) for item in manifest.host_rows]),
                    manifest.finalization_digest,
                    manifest.prompt_digest,
                    manifest.prompt_file_version_id,
                    None if manifest.created_at is None else require_aware(manifest.created_at),
                    None if manifest.finalized_at is None else require_aware(manifest.finalized_at),
                    manifest.row_version,
                ),
            )

    def save_finalized(self, manifest: StoredContextManifest, *, expected_version: int) -> None:
        with translated_cursor(self._conn) as cur:
            cur.execute(
                _UPDATE_FINALIZED,
                (
                    manifest.state.value,
                    to_jsonb(dict(manifest.manifest_document)),
                    to_jsonb([dict(item) for item in manifest.host_rows]),
                    manifest.finalization_digest,
                    manifest.prompt_digest,
                    manifest.prompt_file_version_id,
                    None if manifest.finalized_at is None else require_aware(manifest.finalized_at),
                    manifest.row_version,
                    manifest.id,
                    expected_version,
                ),
            )
            if cur.fetchone() is None:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    f"context manifest version conflict for {manifest.id}",
                    details={"kind": "context_manifest", "expected": expected_version},
                )

    def list_for_run(self, run_id: RunId) -> tuple[StoredContextManifest, ...]:
        with translated_cursor(self._conn) as cur:
            cur.execute(_LIST_FOR_RUN, (run_id,))
            return tuple(_row_to_manifest(row) for row in cur.fetchall())

    def latest_for_task(self, task_id: TaskId) -> StoredContextManifest | None:
        with translated_cursor(self._conn) as cur:
            cur.execute(_LATEST_FOR_TASK, (task_id,))
            row = cur.fetchone()
            return None if row is None else _row_to_manifest(row)
