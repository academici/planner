"""Schema compatibility gate: the database version against the version this code knows (adapters §1.10)."""

from collections.abc import Callable, Sequence
from datetime import datetime
from enum import StrEnum
from functools import cache
from typing import Final

import psycopg

from planner.adapters.postgres.core.errors import translate_pg_error
from planner.adapters.postgres.core.sql_hygiene import (
    BASELINE_VERSION,
    BaselineFingerprint,
    MigrationFile,
    baseline_chain_sha256,
    discover_migrations,
    packaged_baseline,
)
from planner.kernel.errors import PreconditionFailed
from planner.kernel.generated.error_codes import ErrorCode

__all__ = [
    "PostgresSchemaVersionReader",
    "SchemaCompatibility",
    "SchemaVersionReader",
    "read_baseline",
    "read_migration_history",
    "require_baseline",
    "require_empty_database",
]

_TABLE_PROBE: Final = "SELECT pg_catalog.to_regclass('planner_core.schema_migrations') IS NOT NULL"
_BASELINE_PROBE: Final = "SELECT pg_catalog.to_regclass('planner_core.schema_baseline') IS NOT NULL"
_BASELINE_ROW: Final = "SELECT epoch, chain_sha256 FROM planner_core.schema_baseline WHERE id"
_HISTORY: Final = (
    "SELECT version, name, checksum, applied_at FROM planner_core.schema_migrations ORDER BY version"
)
_HISTORY_PAIRS: Final = "SELECT version, name, checksum FROM planner_core.schema_migrations ORDER BY version"
_NONEMPTY_DATABASE: Final = """
SELECT EXISTS (
    SELECT FROM pg_catalog.pg_namespace
    WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
    UNION ALL
    SELECT FROM pg_catalog.pg_depend WHERE objid >= 16384
    UNION ALL
    SELECT FROM pg_catalog.pg_shdepend
    WHERE dbid = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())
      AND deptype = 'o' AND objid >= 16384
    UNION ALL
    SELECT FROM pg_catalog.pg_extension WHERE extname <> 'plpgsql'
    UNION ALL
    SELECT FROM pg_catalog.pg_cast WHERE oid >= 16384
    UNION ALL
    SELECT FROM pg_catalog.pg_largeobject_metadata
    UNION ALL
    SELECT FROM pg_catalog.pg_publication
    UNION ALL
    SELECT FROM pg_catalog.pg_foreign_data_wrapper
)
"""


def read_migration_history(conn: psycopg.Connection) -> dict[int, tuple[str, str]]:
    """Read applied migration ``version -> (filename, checksum)`` entries, or ``{}`` if uninitialized."""
    probe = conn.execute(_TABLE_PROBE).fetchone()
    if probe is None or not probe[0]:
        return {}
    rows = conn.execute(_HISTORY_PAIRS)
    return {int(version): (str(name), str(checksum)) for version, name, checksum in rows}


def read_baseline(conn: psycopg.Connection) -> BaselineFingerprint | None:
    """Read the recorded ``(epoch, chain_sha256)`` baseline marker, or ``None`` if absent."""
    probe = conn.execute(_BASELINE_PROBE).fetchone()
    if probe is None or not probe[0]:
        return None
    row = conn.execute(_BASELINE_ROW).fetchone()
    return None if row is None else (str(row[0]), str(row[1]))


def require_empty_database(conn: psycopg.Connection) -> None:
    """Reject non-empty databases that lack a Planner baseline marker."""
    row = conn.execute(_NONEMPTY_DATABASE).fetchone()
    if row is not None and row[0]:
        raise PreconditionFailed(
            ErrorCode.MIGRATION_CHECKSUM_MISMATCH,
            "Database has objects but no Planner 0.1.0 schema baseline",
            details={"reason": "schema_baseline_missing"},
        )


def require_baseline(marker: BaselineFingerprint | None, expected: BaselineFingerprint) -> None:
    """Ensure the database baseline marker matches ``expected``."""
    if marker != expected:
        raise PreconditionFailed(
            ErrorCode.MIGRATION_CHECKSUM_MISMATCH,
            "database schema baseline does not match the packaged migrations",
            details={"reason": "schema_baseline_missing" if marker is None else "schema_baseline_mismatch"},
        )


@cache
def _packaged() -> tuple[tuple[int, str, str], ...]:
    return tuple((item.version, item.filename, item.checksum) for item in discover_migrations())


class PostgresSchemaVersionReader[P, A]:
    """Read-only status repository. Bootstrap supplies the owning port's row constructors.

    The adapter depends on scalar SQL rows, without importing handler-bearing bus modules.
    """

    def __init__(
        self,
        conn: psycopg.Connection,
        *,
        packaged_row: Callable[[int, str, str], P],
        applied_row: Callable[[int, str, str, datetime], A],
    ) -> None:
        self._conn = conn
        self._packaged_row, self._applied_row = packaged_row, applied_row

    def packaged(self) -> tuple[P, ...]:
        return tuple(self._packaged_row(*row) for row in _packaged())

    def applied(self) -> tuple[A, ...]:
        try:
            probe = self._conn.execute(_TABLE_PROBE).fetchone()
            if probe is None or not probe[0]:
                return ()
            return tuple(self._applied_row(*row) for row in self._conn.execute(_HISTORY))
        except psycopg.Error as error:
            raise translate_pg_error(error) from error

    def check_baseline(self) -> None:
        try:
            require_baseline(read_baseline(self._conn), packaged_baseline())
        except psycopg.Error as error:
            raise translate_pg_error(error) from error


class SchemaCompatibility(StrEnum):
    COMPATIBLE = "compatible"
    NOT_MIGRATED = "not_migrated"  # no history table, or the database is older than the code
    TOO_NEW = "too_new"  # the database is newer than the code
    INVALID = "invalid"


class SchemaVersionReader:
    """Read the migration history and verify its baseline against the packaged prefix."""

    def __init__(self, known_version: int, *, files: Sequence[MigrationFile] | None = None) -> None:
        if isinstance(known_version, bool) or known_version < 0:
            raise ValueError("known_version must be a non-negative integer")
        self._known = known_version
        self._files = files

    @property
    def known_version(self) -> int:
        return self._known

    def read(self, conn: psycopg.Connection) -> int | None:
        """The verified applied maximum, or ``None`` for a missing or empty history."""
        return self.read_fingerprint(conn)[0]

    def read_fingerprint(self, conn: psycopg.Connection) -> tuple[int | None, BaselineFingerprint | None]:
        with conn.transaction():
            history = read_migration_history(conn)
            marker = read_baseline(conn)
            if not history and marker is None:
                require_empty_database(conn)
                return None, None
        files = discover_migrations() if self._files is None else self._files
        expected = packaged_baseline(files)
        require_baseline(marker, expected)
        if not history:
            return None, marker
        newest = max(history)
        if not all(version in history for version in range(1, BASELINE_VERSION + 1)):
            raise PreconditionFailed(
                ErrorCode.MIGRATION_CHECKSUM_MISMATCH,
                "migration history is missing a baseline entry",
                details={"reason": "schema_baseline_incomplete"},
            )
        require_baseline((expected[0], baseline_chain_sha256(history)), expected)
        if BASELINE_VERSION < newest <= self._known:
            suffix = {
                item.version: (item.filename, item.checksum)
                for item in files
                if BASELINE_VERSION < item.version <= newest
            }
            if suffix != {version: row for version, row in history.items() if version > BASELINE_VERSION}:
                raise PreconditionFailed(
                    ErrorCode.MIGRATION_CHECKSUM_MISMATCH,
                    "migration history does not match the packaged migrations after the baseline",
                    details={"reason": "migration_history_mismatch"},
                )
        return newest, marker

    def compatibility(self, conn: psycopg.Connection) -> SchemaCompatibility:
        try:
            return self.classify(self.read(conn))
        except PreconditionFailed as error:
            if error.code is ErrorCode.MIGRATION_CHECKSUM_MISMATCH:
                return SchemaCompatibility.INVALID
            raise

    def classify(self, applied: int | None) -> SchemaCompatibility:
        if applied is None or applied < self._known:
            return SchemaCompatibility.NOT_MIGRATED
        if applied > self._known:
            return SchemaCompatibility.TOO_NEW
        return SchemaCompatibility.COMPATIBLE

    def require(self, conn: psycopg.Connection) -> int:
        """The applied version when it equals the known one; otherwise ``SCHEMA_NOT_MIGRATED`` /
        ``SCHEMA_TOO_NEW``."""
        applied = self.read(conn)
        state = self.classify(applied)
        if applied is None or state is SchemaCompatibility.NOT_MIGRATED:  # classify(None) is NOT_MIGRATED
            raise PreconditionFailed(
                ErrorCode.SCHEMA_NOT_MIGRATED,
                "database schema is not migrated",
                details={
                    "database_version": applied,
                    "code_version": self._known,
                    "hint": "planner db migrate",
                },
            )
        if state is SchemaCompatibility.TOO_NEW:
            raise PreconditionFailed(
                ErrorCode.SCHEMA_TOO_NEW,
                "database schema is newer than this code",
                details={"database_version": applied, "code_version": self._known},
            )
        return applied
