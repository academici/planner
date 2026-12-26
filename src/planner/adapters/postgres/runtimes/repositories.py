"""PostgreSQL repository adapters for ``planner_runtimes``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

import psycopg

from planner.adapters.postgres.core.errors import translated_cursor
from planner.adapters.postgres.core.jsonb import require_aware, to_jsonb
from planner.kernel.ids import HostId, ProjectId, WorkspaceId
from planner.modules.runtimes.domain.capability import (
    Capability,
    CapabilityStatus,
    CapabilityVerificationRecord,
)
from planner.modules.runtimes.domain.catalog import (
    ModelCatalog,
    ModelClass,
    ModelEntry,
    ModelStatus,
    RuntimeCatalogSection,
)
from planner.modules.runtimes.domain.host_registry import (
    HostModelAvailability,
    HostRuntimeRecord,
    ProjectRuntimePolicy,
)

__all__ = [
    "PostgresCapabilityVerificationRepository",
    "PostgresHostRuntimeRepository",
    "PostgresModelCatalogRepository",
    "PostgresProjectRuntimePolicyRepository",
]

_UPSERT_HOST_RUNTIME: Final = """
INSERT INTO planner_runtimes.host_runtimes
    (workspace_id, host_id, runtime_id, adapter_version, auth_state,
     binary_version, capabilities, reported_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (workspace_id, host_id, runtime_id) DO UPDATE
   SET adapter_version = EXCLUDED.adapter_version,
       auth_state = EXCLUDED.auth_state,
       binary_version = EXCLUDED.binary_version,
       capabilities = EXCLUDED.capabilities,
       reported_at = EXCLUDED.reported_at
"""

_SELECT_HOST_RUNTIMES: Final = """
SELECT workspace_id, host_id, runtime_id, adapter_version, auth_state,
       binary_version, capabilities, reported_at
  FROM planner_runtimes.host_runtimes
 WHERE workspace_id = %s AND host_id = %s
 ORDER BY runtime_id
"""

_SELECT_WORKSPACE_RUNTIMES: Final = """
SELECT workspace_id, host_id, runtime_id, adapter_version, auth_state,
       binary_version, capabilities, reported_at
  FROM planner_runtimes.host_runtimes
 WHERE workspace_id = %s
 ORDER BY host_id, runtime_id
"""

_UPSERT_MODEL_AVAILABILITY: Final = """
INSERT INTO planner_runtimes.host_model_availability
    (workspace_id, host_id, runtime_id, model_id, effort, available, observed_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (workspace_id, host_id, runtime_id, model_id, effort) DO UPDATE
   SET available = EXCLUDED.available,
       observed_at = EXCLUDED.observed_at
"""

_SELECT_MODEL_AVAILABILITY: Final = """
SELECT workspace_id, host_id, runtime_id, model_id, effort, available, observed_at
  FROM planner_runtimes.host_model_availability
 WHERE workspace_id = %s AND host_id = %s
 ORDER BY runtime_id, model_id, effort
"""

_INSERT_CAPABILITY_VERIFICATION: Final = """
INSERT INTO planner_runtimes.capability_verifications
    (id, workspace_id, host_id, runtime_id, adapter_version, capability, status,
     evidence_digest, details, verified_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

_SELECT_CAPABILITY_VERIFICATIONS: Final = """
SELECT id, workspace_id, host_id, runtime_id, adapter_version, capability, status,
       evidence_digest, details, verified_at
  FROM planner_runtimes.capability_verifications
 WHERE workspace_id = %s AND host_id = %s AND runtime_id = %s
 ORDER BY verified_at, id
"""

_SELECT_CAPABILITY_VERIFICATIONS_FOR_VERSION: Final = """
SELECT id, workspace_id, host_id, runtime_id, adapter_version, capability, status,
       evidence_digest, details, verified_at
  FROM planner_runtimes.capability_verifications
 WHERE workspace_id = %s AND host_id = %s AND runtime_id = %s AND adapter_version = %s
 ORDER BY verified_at, id
"""

_UPSERT_MODEL_CATALOG: Final = """
INSERT INTO planner_runtimes.model_catalogs
    (workspace_id, catalog_version, digest, document, updated_at)
VALUES (%s, %s, %s, %s, now())
ON CONFLICT (workspace_id) DO UPDATE
   SET catalog_version = EXCLUDED.catalog_version,
       digest = EXCLUDED.digest,
       document = EXCLUDED.document,
       updated_at = EXCLUDED.updated_at
"""

_SELECT_MODEL_CATALOG: Final = """
SELECT catalog_version, digest, document
  FROM planner_runtimes.model_catalogs
 WHERE workspace_id = %s
"""

_UPSERT_PROJECT_POLICY: Final = """
INSERT INTO planner_runtimes.project_runtime_policies
    (workspace_id, project_id, allowed_runtimes, preferred_runtimes, required_capabilities,
     config_isolation_required, degraded_allow, unknown_model, row_version, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now()))
ON CONFLICT (project_id) DO UPDATE
   SET allowed_runtimes = EXCLUDED.allowed_runtimes,
       preferred_runtimes = EXCLUDED.preferred_runtimes,
       required_capabilities = EXCLUDED.required_capabilities,
       config_isolation_required = EXCLUDED.config_isolation_required,
       degraded_allow = EXCLUDED.degraded_allow,
       unknown_model = EXCLUDED.unknown_model,
       row_version = planner_runtimes.project_runtime_policies.row_version + 1,
       updated_at = EXCLUDED.updated_at
"""

_SELECT_PROJECT_POLICY: Final = """
SELECT workspace_id, project_id, allowed_runtimes, preferred_runtimes, required_capabilities,
       config_isolation_required, degraded_allow, unknown_model, row_version, updated_at
  FROM planner_runtimes.project_runtime_policies
 WHERE project_id = %s
"""


def _row_to_host_runtime(row: tuple[Any, ...]) -> HostRuntimeRecord:
    return HostRuntimeRecord(
        workspace_id=WorkspaceId(cast("UUID", row[0])),
        host_id=HostId(cast("UUID", row[1])),
        runtime_id=cast("str", row[2]),
        adapter_version=cast("str", row[3]),
        auth_state=cast("str", row[4]),
        binary_version=cast("str | None", row[5]),
        capabilities=tuple(cast("Sequence[str]", row[6] or ())),
        reported_at=cast("datetime", row[7]),
    )


def _row_to_availability(row: tuple[Any, ...]) -> HostModelAvailability:
    return HostModelAvailability(
        workspace_id=WorkspaceId(cast("UUID", row[0])),
        host_id=HostId(cast("UUID", row[1])),
        runtime_id=cast("str", row[2]),
        model_id=cast("str", row[3]),
        effort=cast("str", row[4]),
        available=bool(row[5]),
        observed_at=cast("datetime", row[6]),
    )


def _row_to_verification(row: tuple[Any, ...]) -> CapabilityVerificationRecord:
    return CapabilityVerificationRecord(
        id=cast("UUID", row[0]),
        workspace_id=WorkspaceId(cast("UUID", row[1])),
        host_id=HostId(cast("UUID", row[2])),
        runtime_id=cast("str", row[3]),
        adapter_version=cast("str", row[4]),
        capability=Capability(cast("str", row[5])),
        status=CapabilityStatus(cast("str", row[6])),
        evidence_digest=cast("str | None", row[7]),
        details=cast("Mapping[str, Any]", row[8] or {}),
        verified_at=cast("datetime", row[9]),
    )


def _catalog_from_document(catalog_version: str, digest: str, doc: Mapping[str, Any]) -> ModelCatalog:
    runtimes_raw = cast("Mapping[str, Mapping[str, Any]]", doc.get("runtimes", {}))
    sections: dict[str, RuntimeCatalogSection] = {}
    for rid, sec in runtimes_raw.items():
        models_raw = cast("Sequence[Mapping[str, Any]]", sec.get("models", ()))
        models = tuple(
            ModelEntry(
                id=str(m["id"]),
                runtime_id=str(m["runtime_id"]),
                classes=frozenset(ModelClass(str(c)) for c in cast("Sequence[Any]", m.get("classes", ()))),
                context_window_tokens=int(m["context_window_tokens"]),
                status=ModelStatus(str(m.get("status", "confirmed"))),
            )
            for m in models_raw
        )
        class_sel_raw = cast("Mapping[str, Sequence[Any]]", sec.get("class_selectors", {}))
        effort_sel_raw = cast("Mapping[str, Any]", sec.get("effort_selectors", {}))
        sections[rid] = RuntimeCatalogSection(
            runtime_id=str(sec.get("runtime_id", rid)),
            class_selectors={k: tuple(str(v) for v in vs) for k, vs in class_sel_raw.items()},
            effort_selectors={k: str(v) for k, v in effort_sel_raw.items()},
            models=models,
        )
    return ModelCatalog(catalog_version=catalog_version, digest=digest, runtimes=sections)


class PostgresHostRuntimeRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def upsert_many(self, records: Sequence[HostRuntimeRecord]) -> None:
        with translated_cursor(self._conn) as cur:
            for item in records:
                cur.execute(
                    _UPSERT_HOST_RUNTIME,
                    (
                        item.workspace_id,
                        item.host_id,
                        item.runtime_id,
                        item.adapter_version,
                        item.auth_state,
                        item.binary_version,
                        list(item.capabilities),
                        require_aware(item.reported_at),
                    ),
                )

    def for_host(self, workspace_id: WorkspaceId, host_id: HostId) -> tuple[HostRuntimeRecord, ...]:
        with translated_cursor(self._conn) as cur:
            cur.execute(_SELECT_HOST_RUNTIMES, (workspace_id, host_id))
            return tuple(_row_to_host_runtime(row) for row in cur.fetchall())

    def list_workspace(self, workspace_id: WorkspaceId) -> tuple[HostRuntimeRecord, ...]:
        with translated_cursor(self._conn) as cur:
            cur.execute(_SELECT_WORKSPACE_RUNTIMES, (workspace_id,))
            return tuple(_row_to_host_runtime(row) for row in cur.fetchall())

    def set_model_availability(self, records: Sequence[HostModelAvailability]) -> None:
        with translated_cursor(self._conn) as cur:
            for item in records:
                cur.execute(
                    _UPSERT_MODEL_AVAILABILITY,
                    (
                        item.workspace_id,
                        item.host_id,
                        item.runtime_id,
                        item.model_id,
                        item.effort,
                        item.available,
                        require_aware(item.observed_at),
                    ),
                )

    def model_availability_for_host(
        self, workspace_id: WorkspaceId, host_id: HostId
    ) -> tuple[HostModelAvailability, ...]:
        with translated_cursor(self._conn) as cur:
            cur.execute(_SELECT_MODEL_AVAILABILITY, (workspace_id, host_id))
            return tuple(_row_to_availability(row) for row in cur.fetchall())


class PostgresCapabilityVerificationRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def record(self, item: CapabilityVerificationRecord) -> None:
        with translated_cursor(self._conn) as cur:
            cur.execute(
                _INSERT_CAPABILITY_VERIFICATION,
                (
                    item.id,
                    item.workspace_id,
                    item.host_id,
                    item.runtime_id,
                    item.adapter_version,
                    item.capability.value,
                    item.status.value,
                    item.evidence_digest,
                    to_jsonb(dict(item.details)),
                    require_aware(item.verified_at),
                ),
            )

    def for_host_runtime(
        self,
        workspace_id: WorkspaceId,
        host_id: HostId,
        runtime_id: str,
        *,
        adapter_version: str | None = None,
    ) -> tuple[CapabilityVerificationRecord, ...]:
        with translated_cursor(self._conn) as cur:
            if adapter_version is not None:
                cur.execute(
                    _SELECT_CAPABILITY_VERIFICATIONS_FOR_VERSION,
                    (workspace_id, host_id, runtime_id, adapter_version),
                )
            else:
                cur.execute(_SELECT_CAPABILITY_VERIFICATIONS, (workspace_id, host_id, runtime_id))
            return tuple(_row_to_verification(row) for row in cur.fetchall())


class PostgresModelCatalogRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get_active(self, workspace_id: WorkspaceId) -> ModelCatalog | None:
        with translated_cursor(self._conn) as cur:
            cur.execute(_SELECT_MODEL_CATALOG, (workspace_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return _catalog_from_document(
                cast("str", row[0]),
                cast("str", row[1]),
                cast("Mapping[str, Any]", row[2]),
            )

    def save_active(self, workspace_id: WorkspaceId, catalog: ModelCatalog) -> None:
        with translated_cursor(self._conn) as cur:
            cur.execute(
                _UPSERT_MODEL_CATALOG,
                (
                    workspace_id,
                    catalog.catalog_version,
                    catalog.digest,
                    to_jsonb(catalog.to_wire()),
                ),
            )


class PostgresProjectRuntimePolicyRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, project_id: ProjectId) -> ProjectRuntimePolicy | None:
        with translated_cursor(self._conn) as cur:
            cur.execute(_SELECT_PROJECT_POLICY, (project_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return ProjectRuntimePolicy(
                workspace_id=WorkspaceId(cast("UUID", row[0])),
                project_id=ProjectId(cast("UUID", row[1])),
                allowed_runtimes=tuple(cast("Sequence[str]", row[2] or ())),
                preferred_runtimes=tuple(cast("Sequence[str]", row[3] or ())),
                required_capabilities=frozenset(
                    Capability(item) for item in cast("Sequence[str]", row[4] or ())
                ),
                config_isolation_required=bool(row[5]),
                degraded_allow=tuple(cast("Sequence[str]", row[6] or ())),
                unknown_model=cast("str", row[7]),
                row_version=int(row[8]),
                updated_at=cast("datetime | None", row[9]),
            )

    def save(self, policy: ProjectRuntimePolicy) -> None:
        with translated_cursor(self._conn) as cur:
            cur.execute(
                _UPSERT_PROJECT_POLICY,
                (
                    policy.workspace_id,
                    policy.project_id,
                    list(policy.allowed_runtimes),
                    list(policy.preferred_runtimes),
                    sorted(cap.value for cap in policy.required_capabilities),
                    policy.config_isolation_required,
                    list(policy.degraded_allow),
                    policy.unknown_model,
                    policy.row_version,
                    None if policy.updated_at is None else require_aware(policy.updated_at),
                ),
            )
