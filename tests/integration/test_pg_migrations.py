"""PostgreSQL 16+ migration application, idempotency, and zero-drift verification tests (FC-06)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from planner.adapters.postgres.core.schema_version import SchemaVersionReader
from planner.adapters.postgres.core.sql_hygiene import BASELINE_VERSION, packaged_baseline
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import verify_pg_migrations as vpm  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.pg]


def test_pg_migrations_offline_chain_and_drift_diff() -> None:
    """Offline check: packaged SQL migrations are hygienic and drift diff flags missing/extra objects."""
    chain = vpm.validate_packaged_migrations()
    assert len(chain) >= 1
    assert chain[0].version == BASELINE_VERSION
    assert chain[0].filename == "0001_planner_baseline.sql"

    schemas, tables = vpm.extract_expected_objects(vpm.DEFAULT_SQL_DIR, chain)
    assert "planner_core" in schemas
    assert "planner_execution" in schemas
    assert ("planner_core", "schema_migrations") in tables
    assert ("planner_core", "schema_baseline") in tables
    assert len(schemas) >= 14
    assert len(tables) >= 100

    assert (
        vpm.diff_schema_objects(
            expected_schemas=schemas,
            actual_schemas=schemas,
            expected_tables=tables,
            actual_tables=tables,
        )
        == []
    )
    drift = vpm.diff_schema_objects(
        expected_schemas=schemas,
        actual_schemas=(schemas - {"planner_exports"}) | {"planner_rogue"},
        expected_tables=tables,
        actual_tables=(tables - {("planner_core", "scopes")}) | {("planner_core", "rogue_table")},
    )
    assert any("missing schemas" in item and "planner_exports" in item for item in drift)
    assert any("unexpected schemas" in item and "planner_rogue" in item for item in drift)
    assert any("missing tables" in item and "planner_core.scopes" in item for item in drift)
    assert any("unexpected tables" in item and "planner_core.rogue_table" in item for item in drift)


def test_resolve_dsn_requires_test_url_and_rejects_app_db_before_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1a: ``resolve_dsn`` and ``apply_and_verify_migrations`` never fall back to or touch app DB."""
    connect_calls: list[tuple[Any, ...]] = []

    def _forbid_connect(*args: Any, **kwargs: Any) -> Any:
        connect_calls.append((args, kwargs))
        raise AssertionError("psycopg.connect must not be called for invalid/unsafe test DSN")

    monkeypatch.setattr(psycopg, "connect", _forbid_connect)

    app_dsn = "postgresql://planner:planner_dev@127.0.0.1:54329/planner_dev"
    monkeypatch.setenv("PLANNER_DATABASE_URL", app_dsn)

    # Unset or empty/whitespace PLANNER_TEST_DATABASE_URL must never fall back to PLANNER_DATABASE_URL.
    monkeypatch.delenv("PLANNER_TEST_DATABASE_URL", raising=False)
    with pytest.raises(vpm.MigrationVerificationError, match="PLANNER_TEST_DATABASE_URL"):
        vpm.resolve_dsn()
    assert vpm.main([]) == 1

    for empty_val in ("", "   "):
        monkeypatch.setenv("PLANNER_TEST_DATABASE_URL", empty_val)
        with pytest.raises(vpm.MigrationVerificationError, match="PLANNER_TEST_DATABASE_URL"):
            vpm.resolve_dsn()
        with pytest.raises(vpm.MigrationVerificationError, match="PLANNER_TEST_DATABASE_URL"):
            vpm.resolve_dsn(empty_val)
        assert vpm.main([]) == 1

    # Equal DSN or equivalent alias targeting PLANNER_DATABASE_URL / planner_dev must be rejected pre-connect.
    for unsafe_dsn in (
        app_dsn,
        "postgresql://planner:planner_dev@localhost:54329/planner_dev?sslmode=disable",
        "host=127.0.0.1 port=54329 dbname=planner_dev user=planner",
    ):
        monkeypatch.setenv("PLANNER_TEST_DATABASE_URL", unsafe_dsn)
        with pytest.raises(vpm.MigrationVerificationError, match="Refusing"):
            vpm.resolve_dsn()
        with pytest.raises(vpm.MigrationVerificationError, match="Refusing"):
            vpm.apply_and_verify_migrations(unsafe_dsn)
        assert vpm.main([]) == 1

    monkeypatch.delenv("PLANNER_DATABASE_URL", raising=False)
    with pytest.raises(vpm.MigrationVerificationError, match="planner_dev"):
        vpm.resolve_dsn(app_dsn)

    assert connect_calls == []


def test_schema_snapshot_diff_and_reference_db_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """M1b: snapshot diff detects column/constraint/index drift and temp ref DB is always dropped."""
    base = vpm.SchemaSnapshot(
        schemas=frozenset({"planner_core", "planner_access"}),
        tables=frozenset({("planner_core", "schema_migrations"), ("planner_access", "api_tokens")}),
        columns=frozenset(
            {
                ("planner_access", "api_tokens", "id", "uuid", False),
                ("planner_access", "api_tokens", "assignment_id", "uuid", True),
            }
        ),
        constraints=frozenset(
            {
                ("planner_access", "api_tokens", "pk_api_tokens", "PRIMARY KEY", "PRIMARY KEY (id)"),
                (
                    "planner_access",
                    "api_tokens",
                    "ck_api_tokens__assignment",
                    "CHECK",
                    "CHECK (((kind = 'assignment'::text) = (assignment_id IS NOT NULL)))",
                ),
            }
        ),
        indexes=frozenset(
            {
                (
                    "planner_access",
                    "api_tokens",
                    "ix_api_tokens__assignment_id",
                    "CREATE INDEX ix_api_tokens__assignment_id ON planner_access.api_tokens "
                    "USING btree (assignment_id) WHERE (assignment_id IS NOT NULL)",
                )
            }
        ),
    )
    assert vpm.diff_schema_snapshots(base, base) == []

    drifted = vpm.SchemaSnapshot(
        schemas=base.schemas,
        tables=base.tables,
        columns=(base.columns - {("planner_access", "api_tokens", "assignment_id", "uuid", True)})
        | {
            ("planner_access", "api_tokens", "assignment_id", "text", False),
            ("planner_access", "api_tokens", "rogue_col", "text", True),
        },
        constraints=base.constraints
        - {
            (
                "planner_access",
                "api_tokens",
                "ck_api_tokens__assignment",
                "CHECK",
                "CHECK (((kind = 'assignment'::text) = (assignment_id IS NOT NULL)))",
            )
        },
        indexes=frozenset(),
    )
    drift = vpm.diff_schema_snapshots(base, drifted)
    assert any("unexpected columns" in d and "rogue_col" in d for d in drift)
    assert any("mismatched columns" in d and "assignment_id" in d for d in drift)
    assert any("missing constraints" in d and "ck_api_tokens__assignment" in d for d in drift)
    assert any("missing indexes" in d and "ix_api_tokens__assignment_id" in d for d in drift)

    executed_admin_sql: list[str] = []

    class _FakeConn:
        def __init__(self, dbname: str) -> None:
            self.dbname = dbname
            self.info = SimpleNamespace(
                dbname=dbname,
                password=None,
                get_parameters=lambda: {"dbname": dbname},
            )

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, query: Any, *_args: Any) -> Any:
            rendered = query.as_string(None) if hasattr(query, "as_string") else str(query)
            if self.dbname == "postgres":
                executed_admin_sql.append(rendered)
            return SimpleNamespace(fetchone=lambda: (160004,), fetchall=lambda: [])

        def commit(self) -> None:
            return None

    def _fake_connect(dsn: str, **_kwargs: Any) -> _FakeConn:
        params = conninfo_to_dict(dsn)
        return _FakeConn(str(params.get("dbname", "")))

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise vpm.MigrationVerificationError("simulated migration failure")

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    monkeypatch.setattr(vpm, "_apply_pending_migrations", _boom)

    with pytest.raises(vpm.MigrationVerificationError, match="simulated migration failure"):
        vpm.create_reference_snapshot("postgresql://planner:planner_dev@127.0.0.1:54329/planner_test")

    assert any("CREATE DATABASE" in stmt and "planner_mig_ref_" in stmt for stmt in executed_admin_sql)
    assert any(
        "DROP DATABASE IF EXISTS" in stmt and "planner_mig_ref_" in stmt and "WITH (FORCE)" in stmt
        for stmt in executed_admin_sql
    )


def test_pg_migrations_apply_idempotency_and_schema_drift_gate() -> None:
    """When ``PLANNER_REQUIRE_PG=1``, verify PG 16+ migration apply, idempotency, and drift detection."""
    if os.environ.get("PLANNER_REQUIRE_PG") != "1":
        pytest.skip("Set PLANNER_REQUIRE_PG=1 to run PostgreSQL migration tests")

    dsn = vpm.resolve_dsn()
    chain = vpm.validate_packaged_migrations()
    known_version = max(item.version for item in chain)
    expected_epoch, expected_sha = packaged_baseline(chain)

    first = vpm.apply_and_verify_migrations(dsn)
    assert first.server_version_num >= vpm.MIN_PG_VERSION_NUM
    assert first.known_version == known_version
    assert first.baseline_epoch == expected_epoch
    assert first.baseline_chain_sha256 == expected_sha
    assert first.verified_schemas >= 14
    assert first.verified_tables >= 100
    assert first.verified_columns > 0
    assert first.verified_constraints > 0
    assert first.verified_indexes > 0

    # Re-applying against an already migrated database must be idempotent with zero pending migrations.
    second = vpm.apply_and_verify_migrations(dsn)
    assert second.applied_before == known_version
    assert second.newly_applied == ()
    assert second.verified_schemas == first.verified_schemas
    assert second.verified_tables == first.verified_tables
    assert second.verified_columns == first.verified_columns
    assert second.verified_constraints == first.verified_constraints
    assert second.verified_indexes == first.verified_indexes

    # Verify-only mode succeeds cleanly with zero drift.
    verified = vpm.apply_and_verify_migrations(dsn, verify_only=True)
    assert verified.newly_applied == ()
    assert verified.known_version == known_version

    # Negative drift probes inside rolled-back transactions leave the test DB untouched.
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        with conn.transaction(force_rollback=True):
            conn.execute("CREATE TABLE planner_core._drift_probe_tmp (id integer PRIMARY KEY)")
            with pytest.raises(vpm.MigrationVerificationError, match="unexpected tables"):
                vpm.verify_schema_drift(conn, chain=chain)

        with conn.transaction(force_rollback=True):
            conn.execute("DROP INDEX planner_access.ix_api_tokens__assignment_id")
            with pytest.raises(
                vpm.MigrationVerificationError,
                match=r"missing indexes.*ix_api_tokens__assignment_id",
            ):
                vpm.verify_schema_drift(conn, chain=chain)

        with conn.transaction(force_rollback=True):
            conn.execute("ALTER TABLE planner_access.api_tokens ADD COLUMN _drift_probe_col text")
            with pytest.raises(
                vpm.MigrationVerificationError,
                match=r"unexpected columns.*_drift_probe_col",
            ):
                vpm.verify_schema_drift(conn, chain=chain)

        with conn.transaction(force_rollback=True):
            conn.execute(
                "UPDATE planner_core.schema_migrations SET checksum = 'sha256:drifted' WHERE version = %s",
                (BASELINE_VERSION,),
            )
            with pytest.raises(PreconditionFailed) as checksum_err:
                SchemaVersionReader(known_version, files=chain).require(conn)
            assert checksum_err.value.code is ErrorCode.MIGRATION_CHECKSUM_MISMATCH
