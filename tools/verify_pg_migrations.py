"""Apply and verify PostgreSQL 16+ migrations and zero schema drift against the test database."""

from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

import psycopg
from psycopg import conninfo, sql

from planner.adapters.postgres.core.schema_version import (
    PostgresSchemaVersionReader,
    SchemaVersionReader,
    read_baseline,
    read_migration_history,
)
from planner.adapters.postgres.core.sql_hygiene import (
    BASELINE_VERSION,
    MigrationFile,
    check_migration_sql,
    discover_migrations,
    packaged_baseline,
)
from planner.kernel.errors import PlannerError

DEFAULT_SQL_DIR: Final = Path(__file__).resolve().parents[1] / "src/planner/adapters/postgres/migrations/sql"
MIN_PG_VERSION_NUM: Final = 160000
BOOKKEEPING_TABLES: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("planner_core", "schema_migrations"),
        ("planner_core", "schema_baseline"),
    }
)

_CREATE_SCHEMA_RE: Final = re.compile(
    r"^\s*CREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_][a-z0-9_]*)\b",
    re.IGNORECASE | re.MULTILINE,
)
_DROP_SCHEMA_RE: Final = re.compile(
    r"^\s*DROP\s+SCHEMA\s+(?:IF\s+EXISTS\s+)?([a-z_][a-z0-9_]*)\b",
    re.IGNORECASE | re.MULTILINE,
)
_CREATE_TABLE_RE: Final = re.compile(
    r"^\s*CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\b",
    re.IGNORECASE | re.MULTILINE,
)
_DROP_TABLE_RE: Final = re.compile(
    r"^\s*DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\b",
    re.IGNORECASE | re.MULTILINE,
)

_BOOKKEEPING_DDL: Final = """
CREATE SCHEMA IF NOT EXISTS planner_core;
CREATE TABLE planner_core.schema_migrations (
    version integer PRIMARY KEY CHECK (version > 0),
    name text NOT NULL UNIQUE,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE planner_core.schema_baseline (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    epoch text NOT NULL,
    chain_sha256 text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
"""
_TABLE_EXISTS_SQL: Final = "SELECT pg_catalog.to_regclass(%s) IS NOT NULL"
_LIST_PLANNER_SCHEMAS_SQL: Final = (
    "SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname LIKE 'planner\\_%' ORDER BY nspname"
)
_LIST_PLANNER_TABLES_SQL: Final = """
SELECT n.nspname, c.relname
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname LIKE 'planner\\_%'
  AND c.relkind IN ('r', 'p')
ORDER BY n.nspname, c.relname
"""
_LIST_PLANNER_COLUMNS_SQL: Final = """
SELECT
    n.nspname,
    c.relname,
    a.attname,
    pg_catalog.format_type(a.atttypid, a.atttypmod),
    NOT a.attnotnull
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname LIKE 'planner\\_%'
  AND c.relkind IN ('r', 'p')
  AND a.attnum > 0
  AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attname
"""
_LIST_PLANNER_CONSTRAINTS_SQL: Final = """
SELECT
    n.nspname,
    c.relname,
    con.conname,
    con.contype::text,
    pg_catalog.pg_get_constraintdef(con.oid, true)
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname LIKE 'planner\\_%'
  AND c.relkind IN ('r', 'p')
  AND con.contype IN ('p', 'u', 'f', 'c')
ORDER BY n.nspname, c.relname, con.conname
"""
_LIST_PLANNER_INDEXES_SQL: Final = """
SELECT
    schemaname,
    tablename,
    indexname,
    indexdef
FROM pg_catalog.pg_indexes
WHERE schemaname LIKE 'planner\\_%'
ORDER BY schemaname, tablename, indexname
"""
_CONSTRAINT_TYPE_LABELS: Final[dict[str, str]] = {
    "p": "PRIMARY KEY",
    "u": "UNIQUE",
    "f": "FOREIGN KEY",
    "c": "CHECK",
}
_NON_TEST_APP_DBNAMES: Final[frozenset[str]] = frozenset(
    {"planner_dev", "planner_projects", "planner_host", "postgres", "template0", "template1"}
)
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_INSERT_MIGRATION_SQL: Final = (
    "INSERT INTO planner_core.schema_migrations (version, name, checksum) VALUES (%s, %s, %s)"
)
_INSERT_BASELINE_SQL: Final = (
    "INSERT INTO planner_core.schema_baseline (id, epoch, chain_sha256) VALUES (true, %s, %s)"
)


class MigrationVerificationError(RuntimeError):
    """Raised when PostgreSQL migration application or zero-drift verification fails."""


@dataclass(frozen=True, slots=True)
class SchemaSnapshot:
    """Normalized PostgreSQL catalog snapshot for ``planner_*`` schemas."""

    schemas: frozenset[str]
    tables: frozenset[tuple[str, str]]
    columns: frozenset[tuple[str, str, str, str, bool]]
    constraints: frozenset[tuple[str, str, str, str, str]]
    indexes: frozenset[tuple[str, str, str, str]]


@dataclass(frozen=True, slots=True)
class MigrationVerificationReport:
    """Summary of PostgreSQL migration application and schema-drift verification."""

    server_version_num: int
    known_version: int
    applied_before: int
    newly_applied: tuple[int, ...]
    baseline_epoch: str
    baseline_chain_sha256: str
    verified_schemas: int
    verified_tables: int
    verified_columns: int = 0
    verified_constraints: int = 0
    verified_indexes: int = 0


def _dsn_identity(dsn: str) -> tuple[str, str, str] | None:
    """Return canonical ``(host, port, dbname)`` for a PostgreSQL DSN, or ``None`` if unparseable."""
    try:
        params = conninfo.conninfo_to_dict(dsn)
    except psycopg.Error:
        return None
    raw_host = str(params.get("hostaddr") or params.get("host") or "").strip().lower()
    norm_host = "localhost" if raw_host in _LOOPBACK_HOSTS else raw_host
    port = str(params.get("port") or "5432").strip()
    dbname = str(params.get("dbname") or params.get("user") or "").strip()
    return norm_host, port, dbname


def _ensure_safe_test_dsn(dsn: str) -> None:
    """Reject empty DSNs and any DSN targeting ``PLANNER_DATABASE_URL`` or the non-test app DB."""
    cleaned = dsn.strip()
    if not cleaned:
        raise MigrationVerificationError(
            "PLANNER_TEST_DATABASE_URL is required and must be non-empty "
            "(refusing to fall back to PLANNER_DATABASE_URL)"
        )
    app_dsn = (os.environ.get("PLANNER_DATABASE_URL") or "").strip()
    if app_dsn:
        if cleaned == app_dsn:
            raise MigrationVerificationError(
                "Refusing to run PG migration verifier against PLANNER_DATABASE_URL; "
                "use an isolated test database in PLANNER_TEST_DATABASE_URL"
            )
        target_id = _dsn_identity(cleaned)
        app_id = _dsn_identity(app_dsn)
        if target_id is not None and app_id is not None and target_id == app_id:
            raise MigrationVerificationError(
                "Refusing to run PG migration verifier: test DSN targets the same database "
                "as PLANNER_DATABASE_URL"
            )
    target_id = _dsn_identity(cleaned)
    if target_id is None:
        raise MigrationVerificationError(
            "Refusing to run PG migration verifier: PLANNER_TEST_DATABASE_URL is not a valid PostgreSQL DSN"
        )
    if target_id[2] in _NON_TEST_APP_DBNAMES:
        raise MigrationVerificationError(
            f"Refusing to run PG migration verifier against non-test application database {target_id[2]!r}"
        )


def resolve_dsn(explicit_dsn: str | None = None) -> str:
    """Resolve and validate the test PostgreSQL DSN (never falls back to ``PLANNER_DATABASE_URL``)."""
    if explicit_dsn is not None:
        dsn = explicit_dsn.strip()
        if not dsn:
            raise MigrationVerificationError(
                "Target PostgreSQL test DSN must be non-empty (set PLANNER_TEST_DATABASE_URL)"
            )
    else:
        raw_test_dsn = os.environ.get("PLANNER_TEST_DATABASE_URL")
        dsn = raw_test_dsn.strip() if raw_test_dsn is not None else ""
        if not dsn:
            raise MigrationVerificationError(
                "PLANNER_TEST_DATABASE_URL is required and must be non-empty "
                "(refusing to fall back to PLANNER_DATABASE_URL)"
            )
    _ensure_safe_test_dsn(dsn)
    return dsn


def validate_packaged_migrations(root: Path = DEFAULT_SQL_DIR) -> tuple[MigrationFile, ...]:
    """Discover and validate all packaged SQL migrations offline (chain + transactional hygiene)."""
    chain = discover_migrations(root)
    if not chain:
        raise MigrationVerificationError(f"empty migration chain under {root}")
    for item in chain:
        if item.kind == "py":
            continue
        source = (root / item.filename).read_text(encoding="utf-8")
        if not source.strip() or "\0" in source:
            raise MigrationVerificationError(f"{item.filename}: empty SQL or NUL byte")
        check_migration_sql(source, file=item.filename)
    return chain


def extract_expected_objects(
    root: Path,
    chain: Sequence[MigrationFile],
) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
    """Parse expected ``planner_*`` schemas and base tables declared by the packaged SQL migrations."""
    schemas: set[str] = {"planner_core"}
    tables: set[tuple[str, str]] = set(BOOKKEEPING_TABLES)
    for item in chain:
        if item.kind == "py":
            continue
        source = (root / item.filename).read_text(encoding="utf-8")
        for match in _CREATE_SCHEMA_RE.finditer(source):
            schemas.add(match.group(1).lower())
        for match in _DROP_SCHEMA_RE.finditer(source):
            dropped = match.group(1).lower()
            schemas.discard(dropped)
            tables = {pair for pair in tables if pair[0] != dropped}
        for match in _CREATE_TABLE_RE.finditer(source):
            tables.add((match.group(1).lower(), match.group(2).lower()))
        for match in _DROP_TABLE_RE.finditer(source):
            tables.discard((match.group(1).lower(), match.group(2).lower()))
    return frozenset(schemas), frozenset(tables)


def diff_schema_objects(
    *,
    expected_schemas: frozenset[str],
    actual_schemas: frozenset[str],
    expected_tables: frozenset[tuple[str, str]],
    actual_tables: frozenset[tuple[str, str]],
) -> list[str]:
    """Return human-readable drift descriptions between expected and live PostgreSQL objects."""
    issues: list[str] = []
    missing_schemas = sorted(expected_schemas - actual_schemas)
    extra_schemas = sorted(actual_schemas - expected_schemas)
    missing_tables = sorted(f"{schema}.{table}" for schema, table in (expected_tables - actual_tables))
    extra_tables = sorted(f"{schema}.{table}" for schema, table in (actual_tables - expected_tables))
    if missing_schemas:
        issues.append(f"missing schemas: {', '.join(missing_schemas)}")
    if extra_schemas:
        issues.append(f"unexpected schemas: {', '.join(extra_schemas)}")
    if missing_tables:
        issues.append(f"missing tables ({len(missing_tables)}): {', '.join(missing_tables)}")
    if extra_tables:
        issues.append(f"unexpected tables ({len(extra_tables)}): {', '.join(extra_tables)}")
    return issues


def verify_server_version(conn: psycopg.Connection) -> int:
    """Assert that the connected PostgreSQL server is version 16+ and return ``server_version_num``."""
    row = conn.execute("SHOW server_version_num").fetchone()
    if row is None:
        raise MigrationVerificationError("PostgreSQL server_version_num returned no row")
    version_num = int(row[0])
    if version_num < MIN_PG_VERSION_NUM:
        raise MigrationVerificationError(f"PostgreSQL 16+ required, got server_version_num={version_num}")
    return version_num


def _table_exists(conn: psycopg.Connection, regclass_name: str) -> bool:
    row = conn.execute(_TABLE_EXISTS_SQL, (regclass_name,)).fetchone()
    return bool(row is not None and row[0])


def _apply_one_sql_migration(conn: psycopg.Connection, root: Path, item: MigrationFile) -> None:
    if item.kind == "py":
        raise MigrationVerificationError(f"unsupported Python migration in SQL verifier: {item.filename}")
    sql_text = (root / item.filename).read_text(encoding="utf-8")
    conn.execute(sql_text)  # type: ignore[arg-type]
    conn.execute(_INSERT_MIGRATION_SQL, (item.version, item.filename, item.checksum))


def _apply_pending_migrations(
    conn: psycopg.Connection,
    root: Path,
    chain: Sequence[MigrationFile],
) -> tuple[int, tuple[int, ...]]:
    known_version = max(item.version for item in chain)
    has_history = _table_exists(conn, "planner_core.schema_migrations")
    has_baseline = _table_exists(conn, "planner_core.schema_baseline")
    if has_history != has_baseline:
        raise MigrationVerificationError(
            "corrupt migration bookkeeping: only one of planner_core.schema_migrations / "
            "planner_core.schema_baseline exists"
        )

    newly_applied: list[int] = []
    if not has_history:
        existing_schemas = [str(row[0]) for row in conn.execute(_LIST_PLANNER_SCHEMAS_SQL).fetchall()]
        if existing_schemas:
            raise MigrationVerificationError(
                "schema drift: untracked planner_* schemas exist without migration bookkeeping: "
                + ", ".join(existing_schemas)
            )
        conn.commit()
        epoch, chain_sha = packaged_baseline(chain)
        with conn.transaction():
            conn.execute(_BOOKKEEPING_DDL)
            for item in chain:
                if item.version <= BASELINE_VERSION:
                    _apply_one_sql_migration(conn, root, item)
                    newly_applied.append(item.version)
            conn.execute(_INSERT_BASELINE_SQL, (epoch, chain_sha))
        for item in chain:
            if item.version > BASELINE_VERSION:
                with conn.transaction():
                    _apply_one_sql_migration(conn, root, item)
                    newly_applied.append(item.version)
        return 0, tuple(newly_applied)

    conn.commit()
    reader = SchemaVersionReader(known_version, files=chain)
    applied_version, _marker = reader.read_fingerprint(conn)
    if applied_version is not None and applied_version > known_version:
        raise MigrationVerificationError(
            f"database schema version {applied_version} is newer than packaged version {known_version}"
        )
    applied_before = applied_version or 0
    for item in chain:
        if item.version <= applied_before:
            continue
        with conn.transaction():
            _apply_one_sql_migration(conn, root, item)
            newly_applied.append(item.version)
    return applied_before, tuple(newly_applied)


def _normalize_sql_def(definition: str) -> str:
    return " ".join(definition.strip().split())


def collect_schema_snapshot(conn: psycopg.Connection) -> SchemaSnapshot:
    """Collect normalized ``planner_*`` schemas, tables, columns, constraints, and indexes."""
    schemas = frozenset(str(row[0]) for row in conn.execute(_LIST_PLANNER_SCHEMAS_SQL).fetchall())
    tables = frozenset(
        (str(row[0]), str(row[1])) for row in conn.execute(_LIST_PLANNER_TABLES_SQL).fetchall()
    )
    columns = frozenset(
        (str(row[0]), str(row[1]), str(row[2]), str(row[3]), bool(row[4]))
        for row in conn.execute(_LIST_PLANNER_COLUMNS_SQL).fetchall()
    )
    constraints = frozenset(
        (
            str(row[0]),
            str(row[1]),
            str(row[2]),
            _CONSTRAINT_TYPE_LABELS.get(str(row[3]), str(row[3])),
            _normalize_sql_def(str(row[4])),
        )
        for row in conn.execute(_LIST_PLANNER_CONSTRAINTS_SQL).fetchall()
    )
    indexes = frozenset(
        (str(row[0]), str(row[1]), str(row[2]), _normalize_sql_def(str(row[3])))
        for row in conn.execute(_LIST_PLANNER_INDEXES_SQL).fetchall()
    )
    return SchemaSnapshot(
        schemas=schemas,
        tables=tables,
        columns=columns,
        constraints=constraints,
        indexes=indexes,
    )


def _format_drift_items(issues: list[str], label: str, items: Sequence[str]) -> None:
    if items:
        issues.append(f"{label} ({len(items)}): {', '.join(items)}")


def _diff_named_definitions(
    issues: list[str],
    *,
    kind: str,
    expected: dict[tuple[str, str, str], object],
    actual: dict[tuple[str, str, str], object],
) -> None:
    missing = sorted(f"{s}.{t}.{name}" for s, t, name in (expected.keys() - actual.keys()))
    extra = sorted(f"{s}.{t}.{name}" for s, t, name in (actual.keys() - expected.keys()))
    mismatched = sorted(
        f"{s}.{t}.{name} (expected={expected[(s, t, name)]!r}, actual={actual[(s, t, name)]!r})"
        for s, t, name in (expected.keys() & actual.keys())
        if expected[(s, t, name)] != actual[(s, t, name)]
    )
    _format_drift_items(issues, f"missing {kind}", missing)
    _format_drift_items(issues, f"unexpected {kind}", extra)
    _format_drift_items(issues, f"mismatched {kind}", mismatched)


def diff_schema_snapshots(expected: SchemaSnapshot, actual: SchemaSnapshot) -> list[str]:
    """Return human-readable drift descriptions between reference and target ``SchemaSnapshot``."""
    issues = diff_schema_objects(
        expected_schemas=expected.schemas,
        actual_schemas=actual.schemas,
        expected_tables=expected.tables,
        actual_tables=actual.tables,
    )
    _diff_named_definitions(
        issues,
        kind="columns",
        expected={(s, t, col): (dtype, nullable) for s, t, col, dtype, nullable in expected.columns},
        actual={(s, t, col): (dtype, nullable) for s, t, col, dtype, nullable in actual.columns},
    )
    _diff_named_definitions(
        issues,
        kind="constraints",
        expected={(s, t, name): (ctype, cdef) for s, t, name, ctype, cdef in expected.constraints},
        actual={(s, t, name): (ctype, cdef) for s, t, name, ctype, cdef in actual.constraints},
    )
    _diff_named_definitions(
        issues,
        kind="indexes",
        expected={(s, t, name): idef for s, t, name, idef in expected.indexes},
        actual={(s, t, name): idef for s, t, name, idef in actual.indexes},
    )
    return issues


def _replace_dbname(base_dsn: str, dbname: str) -> str:
    params = conninfo.conninfo_to_dict(base_dsn)
    params["dbname"] = dbname
    return conninfo.make_conninfo("", **params)


def _dsn_from_connection(conn: psycopg.Connection) -> str:
    params: dict[str, str] = dict(conn.info.get_parameters())
    if conn.info.password is not None:
        params["password"] = conn.info.password
    return conninfo.make_conninfo("", **params)


def _open_admin_connection(base_dsn: str) -> psycopg.Connection:
    for maintenance_db in ("postgres", "template1"):
        admin_dsn = _replace_dbname(base_dsn, maintenance_db)
        try:
            return psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10)
        except psycopg.OperationalError:
            if maintenance_db == "template1":
                raise
    raise MigrationVerificationError("unable to connect to PostgreSQL maintenance database")


def create_reference_snapshot(
    base_dsn: str,
    *,
    root: Path = DEFAULT_SQL_DIR,
    chain: Sequence[MigrationFile] | None = None,
) -> SchemaSnapshot:
    """Create a temp reference DB, apply migrations cleanly, snapshot catalogs, and always drop it."""
    resolved_chain = validate_packaged_migrations(root) if chain is None else tuple(chain)
    ref_db = f"planner_mig_ref_{secrets.token_hex(6)}"
    ref_dsn = _replace_dbname(base_dsn, ref_db)
    created = False
    try:
        with _open_admin_connection(base_dsn) as admin_conn:
            admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(ref_db)))
            created = True
        with psycopg.connect(ref_dsn, connect_timeout=10) as ref_conn:
            verify_server_version(ref_conn)
            _apply_pending_migrations(ref_conn, root, resolved_chain)
            ref_conn.commit()
            return collect_schema_snapshot(ref_conn)
    finally:
        if created:
            with _open_admin_connection(base_dsn) as admin_conn:
                admin_conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(ref_db))
                )


def verify_schema_drift(
    conn: psycopg.Connection,
    *,
    root: Path = DEFAULT_SQL_DIR,
    chain: Sequence[MigrationFile] | None = None,
    server_dsn: str | None = None,
    reference_snapshot: SchemaSnapshot | None = None,
) -> tuple[SchemaSnapshot, str, str]:
    """Verify ``schema_version``, baseline fingerprint, migration checksums, and live catalog parity."""
    resolved_chain = validate_packaged_migrations(root) if chain is None else tuple(chain)
    known_version = max(item.version for item in resolved_chain)

    reader = SchemaVersionReader(known_version, files=resolved_chain)
    applied_version = reader.require(conn)
    if applied_version != known_version:
        raise MigrationVerificationError(
            f"schema version mismatch: database={applied_version}, expected={known_version}"
        )

    expected_epoch, expected_sha = packaged_baseline(resolved_chain)
    marker = read_baseline(conn)
    if marker != (expected_epoch, expected_sha):
        raise MigrationVerificationError(
            f"schema baseline drift: database={marker!r}, expected={(expected_epoch, expected_sha)!r}"
        )

    history = read_migration_history(conn)
    expected_history = {item.version: (item.filename, item.checksum) for item in resolved_chain}
    if history != expected_history:
        raise MigrationVerificationError(
            "migration history drift: "
            f"database versions={sorted(history)}, expected={sorted(expected_history)}"
        )

    pg_reader: PostgresSchemaVersionReader[tuple[int, str, str], tuple[int, str, str, datetime]] = (
        PostgresSchemaVersionReader(
            conn,
            packaged_row=lambda version, name, checksum: (version, name, checksum),
            applied_row=lambda version, name, checksum, applied_at: (version, name, checksum, applied_at),
        )
    )
    pg_reader.check_baseline()
    applied_rows = [(version, name, checksum) for version, name, checksum, _ts in pg_reader.applied()]
    expected_rows = [(item.version, item.filename, item.checksum) for item in resolved_chain]
    if applied_rows != expected_rows:
        raise MigrationVerificationError(
            "PostgresSchemaVersionReader applied rows do not match packaged migrations"
        )

    expected_schemas, expected_tables = extract_expected_objects(root, resolved_chain)
    actual_snapshot = collect_schema_snapshot(conn)
    static_drift = diff_schema_objects(
        expected_schemas=expected_schemas,
        actual_schemas=actual_snapshot.schemas,
        expected_tables=expected_tables,
        actual_tables=actual_snapshot.tables,
    )
    if static_drift:
        raise MigrationVerificationError("PostgreSQL schema drift detected: " + "; ".join(static_drift))

    resolved_reference = (
        reference_snapshot
        if reference_snapshot is not None
        else create_reference_snapshot(
            server_dsn or _dsn_from_connection(conn),
            root=root,
            chain=resolved_chain,
        )
    )
    drift = diff_schema_snapshots(resolved_reference, actual_snapshot)
    if drift:
        raise MigrationVerificationError("PostgreSQL schema drift detected: " + "; ".join(drift))
    return actual_snapshot, expected_epoch, expected_sha


def apply_and_verify_migrations(
    dsn: str,
    *,
    root: Path = DEFAULT_SQL_DIR,
    verify_only: bool = False,
) -> MigrationVerificationReport:
    """Apply pending SQL migrations (unless ``verify_only``) and verify zero schema drift on PG 16+."""
    _ensure_safe_test_dsn(dsn)
    chain = validate_packaged_migrations(root)
    known_version = max(item.version for item in chain)
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        server_version_num = verify_server_version(conn)
        if verify_only:
            history = read_migration_history(conn)
            applied_before = max(history, default=0)
            newly_applied: tuple[int, ...] = ()
            conn.commit()
        else:
            applied_before, newly_applied = _apply_pending_migrations(conn, root, chain)
        snapshot, epoch, chain_sha = verify_schema_drift(
            conn,
            root=root,
            chain=chain,
            server_dsn=dsn,
        )
        conn.commit()
    return MigrationVerificationReport(
        server_version_num=server_version_num,
        known_version=known_version,
        applied_before=applied_before,
        newly_applied=newly_applied,
        baseline_epoch=epoch,
        baseline_chain_sha256=chain_sha,
        verified_schemas=len(snapshot.schemas),
        verified_tables=len(snapshot.tables),
        verified_columns=len(snapshot.columns),
        verified_constraints=len(snapshot.constraints),
        verified_indexes=len(snapshot.indexes),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=None, help="Target PostgreSQL 16+ DSN")
    parser.add_argument("--root", type=Path, default=DEFAULT_SQL_DIR, help="SQL migrations directory")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify schema version and zero drift without applying pending migrations",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        dsn = resolve_dsn(args.database_url)
        report = apply_and_verify_migrations(dsn, root=args.root, verify_only=bool(args.verify_only))
    except (MigrationVerificationError, PlannerError, psycopg.Error, OSError, ValueError) as exc:
        print(f"PG migration verification failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"Verified PostgreSQL {report.server_version_num}: "
        f"schema_version={report.known_version} "
        f"(applied_before={report.applied_before}, newly_applied={list(report.newly_applied)}), "
        f"baseline={report.baseline_epoch}:{report.baseline_chain_sha256[:12]}, "
        f"schemas={report.verified_schemas}, tables={report.verified_tables}, "
        f"columns={report.verified_columns}, constraints={report.verified_constraints}, "
        f"indexes={report.verified_indexes} (zero drift)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
