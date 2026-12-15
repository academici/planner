"""Local database migration and schema inspection commands (``db status|migrate|verify|snapshot``)."""

from __future__ import annotations

import argparse
from importlib import import_module
from pathlib import Path

from planner.entrypoints.cli._context import CliContext, CliSession
from planner.entrypoints.cli._output import kv_lines, render
from planner.entrypoints.cli._secrets import resolve_secret_ref
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, PreconditionFailed, ValidationFailed
from planner.platform.config.secrets import SecretRef

from . import CommandGroup, SubParsers

__all__ = ["GROUPS", "register"]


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


def _packaged_migrations() -> list[tuple[int, str]]:
    sql_dir = _migration_sql_dir()
    if not sql_dir.is_dir():
        return []
    items: list[tuple[int, str]] = []
    for entry in sorted(sql_dir.iterdir()):
        if entry.is_file() and entry.suffix == ".sql":
            prefix = entry.name.split("_", 1)[0]
            if prefix.isdigit():
                items.append((int(prefix), entry.name))
    return items


def _db_cmd(args: argparse.Namespace, ctx: CliContext) -> int:
    if not isinstance(ctx, CliSession):
        raise TypeError("db commands require CliSession")
    dsn = _resolve_dsn(args, ctx)
    packaged = _packaged_migrations()
    try:
        psycopg = import_module("psycopg")
    except ModuleNotFoundError as exc:
        if args.verb == "status":
            return render(
                ctx,
                {
                    "known_version": max((v for v, _ in packaged), default=0),
                    "packaged": [{"version": v, "name": n} for v, n in packaged],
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
        cur = conn.execute("SELECT to_regclass('planner_core.schema_migrations')")
        exists = cur.fetchone()[0] is not None
        applied: list[int] = []
        if exists:
            rows = conn.execute(
                "SELECT version FROM planner_core.schema_migrations ORDER BY version"
            ).fetchall()
            applied = [int(r[0]) for r in rows]
        known = max((v for v, _ in packaged), default=0)
        current = max(applied, default=0)
        pending = [v for v, _ in packaged if v not in set(applied)]
        if args.verb == "migrate" and not args.dry_run:
            sql_dir = _migration_sql_dir()
            for version, name in packaged:
                if version in set(applied):
                    continue
                if args.target is not None and version > args.target:
                    continue
                conn.execute((sql_dir / name).read_text(encoding="utf-8"))
            conn.commit()
        return render(
            ctx,
            {"known_version": known, "db_version": current, "pending": pending, "applied": applied},
            command=args.command_name,
        )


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
