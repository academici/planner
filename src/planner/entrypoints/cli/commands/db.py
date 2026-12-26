"""Local database migration and schema inspection commands (``db status|migrate|verify|snapshot``)."""

from __future__ import annotations

import argparse
from importlib import import_module
from pathlib import Path
from typing import Any

from planner.adapters.postgres.core.schema_version import (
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
from planner.entrypoints.cli._context import CliContext, CliSession
from planner.entrypoints.cli._output import kv_lines, render
from planner.entrypoints.cli._secrets import resolve_secret_ref
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, PreconditionFailed, ValidationFailed
from planner.platform.config.secrets import SecretRef

from . import CommandGroup, SubParsers

__all__ = ["GROUPS", "register"]

_MIGRATION_LOCK_KEY = 0x504C4E524D494731  # "PLNRMIG1"
_BOOKKEEPING_DDL = """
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
_INSERT_MIGRATION_SQL = (
    "INSERT INTO planner_core.schema_migrations (version, name, checksum) VALUES (%s, %s, %s)"
)
_INSERT_BASELINE_SQL = (
    "INSERT INTO planner_core.schema_baseline (id, epoch, chain_sha256) VALUES (true, %s, %s)"
)


def _resolve_dsn(args: argparse.Namespace, ctx: CliSession) -> str:
    if args.database_url:
        ctx.redactor.register_secret(args.database_url)
        return str(args.database_url)
    try:
        catalog = ctx.profile_catalog()
        name = catalog.select(ctx.options.instance, Path.cwd())
        cfg = catalog.config(name)
    except PreconditionFailed as exc:
        if exc.code is not ErrorCode.BOOTSTRAP_MISSING:
            raise
        raise PreconditionFailed(
            ErrorCode.BOOTSTRAP_MISSING,
            "No bootstrap and no --database-url: migrator DSN is unknown",
            details={"hint": "Pass --database-url URL or configure an embedded profile"},
        ) from exc
    if cfg.access_mode == "http":
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            "db commands require a local embedded profile or --database-url (never run over HTTP)",
        )
    ref = cfg.database_migrator_url or cfg.database_url
    if isinstance(ref, SecretRef):
        return resolve_secret_ref(ref, ctx.environ, on_secret=ctx.redactor.register_secret).reveal()
    if isinstance(ref, str) and ref:
        ctx.redactor.register_secret(ref)
        return ref
    raise PreconditionFailed(ErrorCode.BOOTSTRAP_MISSING, "Database DSN is not configured")


def _migration_sql_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "adapters" / "postgres" / "migrations" / "sql"


def _load_validated_chain(sql_dir: Path) -> tuple[MigrationFile, ...]:
    chain = discover_migrations(sql_dir)
    for item in chain:
        if item.kind != "py":
            sql_text = (sql_dir / item.filename).read_text(encoding="utf-8")
            check_migration_sql(sql_text, file=item.filename)
    return chain


def _table_exists(conn: Any, regclass: str) -> bool:
    row = conn.execute("SELECT pg_catalog.to_regclass(%s) IS NOT NULL", (regclass,)).fetchone()
    return bool(row is not None and row[0])


def _apply_sql_item(conn: Any, sql_dir: Path, item: MigrationFile) -> None:
    if item.kind == "py":
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            f"Unsupported Python migration {item.filename}",
        )
    sql_text = (sql_dir / item.filename).read_text(encoding="utf-8")
    conn.execute(sql_text)
    conn.execute(_INSERT_MIGRATION_SQL, (item.version, item.filename, item.checksum))


def _apply_migrations(
    conn: Any,
    sql_dir: Path,
    chain: tuple[MigrationFile, ...],
    *,
    target: int | None,
) -> list[int]:
    has_history = _table_exists(conn, "planner_core.schema_migrations")
    has_baseline = _table_exists(conn, "planner_core.schema_baseline")
    if has_history != has_baseline:
        raise PreconditionFailed(
            ErrorCode.SCHEMA_INVALID,
            "Corrupt migration bookkeeping: schema_migrations and schema_baseline are out of sync",
        )
    newly_applied: list[int] = []
    if not has_history:
        epoch, chain_sha = packaged_baseline(chain)
        conn.commit()
        with conn.transaction():
            conn.execute(_BOOKKEEPING_DDL)
            for item in chain:
                if item.version <= BASELINE_VERSION and (target is None or item.version <= target):
                    _apply_sql_item(conn, sql_dir, item)
                    newly_applied.append(item.version)
            conn.execute(_INSERT_BASELINE_SQL, (epoch, chain_sha))
        applied_set = set(newly_applied)
    else:
        history = read_migration_history(conn)
        applied_set = set(history)
        conn.commit()

    for item in chain:
        if item.version in applied_set:
            continue
        if target is not None and item.version > target:
            continue
        with conn.transaction():
            _apply_sql_item(conn, sql_dir, item)
            newly_applied.append(item.version)
    return newly_applied


def _db_cmd(args: argparse.Namespace, ctx: CliContext) -> int:
    if not isinstance(ctx, CliSession):
        raise TypeError("db commands require CliSession")
    if args.verb == "snapshot":
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "db snapshot is not available via planner db; use pg_dump or planner backup",
        )
    dsn = _resolve_dsn(args, ctx)
    sql_dir = _migration_sql_dir()
    chain = _load_validated_chain(sql_dir)
    known = max((item.version for item in chain), default=0)
    try:
        psycopg = import_module("psycopg")
    except ModuleNotFoundError as exc:
        if args.verb == "status":
            return render(
                ctx,
                {
                    "known_version": known,
                    "packaged": [{"version": item.version, "name": item.filename} for item in chain],
                    "driver_available": False,
                },
                command=args.command_name,
                human=lambda d: kv_lines(
                    ctx, [("known_version", d["known_version"]), ("driver_available", False)]
                ),
            )
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "psycopg is required for PostgreSQL database operations",
        ) from exc

    with psycopg.connect(dsn) as conn:
        if args.verb == "verify":
            reader = SchemaVersionReader(known, files=chain)
            applied_version = reader.require(conn)
            marker = read_baseline(conn)
            expected_marker = packaged_baseline(chain)
            if marker != expected_marker:
                raise PreconditionFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "Database schema baseline does not match packaged baseline",
                )
            history = read_migration_history(conn)
            expected_history = {item.version: (item.filename, item.checksum) for item in chain}
            if history != expected_history:
                raise PreconditionFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "Database migration history checksums do not match packaged migrations",
                )
            return render(
                ctx,
                {
                    "ok": True,
                    "known_version": known,
                    "db_version": applied_version,
                    "baseline_epoch": expected_marker[0],
                    "applied": sorted(history),
                },
                command=args.command_name,
            )

        newly_applied: list[int] = []
        if args.verb == "migrate" and not args.dry_run:
            conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK_KEY,))
            try:
                newly_applied = _apply_migrations(conn, sql_dir, chain, target=args.target)
            finally:
                conn.commit()
                conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK_KEY,))
                conn.commit()

        has_history = _table_exists(conn, "planner_core.schema_migrations")
        applied = sorted(read_migration_history(conn)) if has_history else []
        current = max(applied, default=0)
        pending = [item.version for item in chain if item.version not in set(applied)]
        payload: dict[str, Any] = {
            "known_version": known,
            "db_version": current,
            "pending": pending,
            "applied": applied,
        }
        if args.verb == "migrate":
            payload["newly_applied"] = newly_applied
            payload["dry_run"] = bool(args.dry_run)
        return render(ctx, payload, command=args.command_name)


def register(sub: SubParsers) -> None:
    parser = sub.add_parser("db", help="manage and inspect the planner PostgreSQL database")
    verbs = parser.add_subparsers(dest="verb", required=True)
    for verb in ("status", "migrate", "verify", "snapshot"):
        cmd = verbs.add_parser(verb, help=f"{verb} database migrations")
        cmd.add_argument("--database-url", default=None)
        if verb == "migrate":
            cmd.add_argument("--target", type=int, default=None)
            cmd.add_argument("--dry-run", action="store_true")
        cmd.set_defaults(run=_db_cmd, command_name=f"db.{verb}")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup("db", "manage database migrations", register, requires_backend=False, order=40),
)
