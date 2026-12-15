"""Offline SQL migration discovery and transactional hygiene checks (no database required)."""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Final, Literal

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import InternalError

__all__ = [
    "BASELINE_EPOCH",
    "BASELINE_VERSION",
    "BaselineFingerprint",
    "MigrationFile",
    "baseline_chain_sha256",
    "check_migration_sql",
    "discover_migrations",
    "packaged_baseline",
    "validate_chain",
]

BASELINE_EPOCH: Final = "0.1.0"
BASELINE_VERSION: Final = 1
type BaselineFingerprint = tuple[str, str]

_FILE_NAME: Final = re.compile(r"^(\d{4})_([a-z]+)_([a-z0-9_]+)(\.data)?\.(sql|py)$")
_MODULES: Final = frozenset(
    {
        "planner",
        "core",
        "config",
        "access",
        "artifacts",
        "context",
        "execution",
        "exports",
        "extensions",
        "integrations",
        "knowledge",
        "learning",
        "planning",
        "policy",
        "runtimes",
        "settings",
        "workspace",
    }
)
_IGNORED: Final = frozenset({"runner_bootstrap.sql", "__init__.py", "__pycache__", "README.md"})
_NO_TRANSACTION_MARKER: Final = re.compile(r"(?:planner|skm):no-transaction", re.IGNORECASE)
_WORD: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LINE_END: Final = re.compile(r"[\r\n]")
_IDENTIFIER: Final = re.compile(r"[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*")
_ROUTINE: Final = re.compile(r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\b", re.IGNORECASE)
_BEGIN_ATOMIC: Final = re.compile(r"\bBEGIN\s+ATOMIC\b", re.IGNORECASE)
_DOLLAR_TAG: Final = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$")
_TRANSACTION_WORDS: Final = frozenset({"BEGIN", "COMMIT", "END", "ROLLBACK", "ABORT"})


@dataclass(frozen=True, slots=True)
class MigrationFile:
    version: int
    module: str
    slug: str
    kind: Literal["sql", "data_sql", "py"]
    checksum: str
    transactional: Literal[True]

    @property
    def filename(self) -> str:
        data = ".data" if self.kind == "data_sql" else ""
        ext = "py" if self.kind == "py" else "sql"
        return f"{self.version:04d}_{self.module}_{self.slug}{data}.{ext}"


def _non_transactional(file: str) -> InternalError:
    return InternalError(
        ErrorCode.INTERNAL_ERROR,
        "migration is not transactional",
        details={"reason": "non_transactional_migration", "file": file},
    )


def _scan(text: str) -> tuple[list[str], list[str]]:  # noqa: PLR0912
    """Split SQL into statements with literals, quoted identifiers, and comments blanked."""
    statements: list[str] = []
    comments: list[str] = []
    buf: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        c = text[i]
        if text.startswith("--", i):
            end = _LINE_END.search(text, i)
            j = n if end is None else end.start()
            comments.append(text[i + 2 : j])
            buf.append(" ")
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            comments.append(text[i + 2 : j])
            buf.append(" ")
            i = j
        elif c in "'\"":
            escapes = (
                c == "'"
                and i > 0
                and text[i - 1] in "eE"
                and (i < 2 or not (text[i - 2].isalnum() or text[i - 2] == "_"))
            )
            j = i + 1
            while j < n:
                if escapes and text[j] == "\\":
                    j += 2
                elif text[j] == c:
                    if text.startswith(c * 2, j):
                        j += 2
                    else:
                        j += 1
                        break
                else:
                    j += 1
            buf.append(" ")
            i = min(j, n)
        elif (
            c == "$"
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))
            and (m := _DOLLAR_TAG.match(text, i))
        ):
            end = text.find(m.group(), m.end())
            buf.append(" ")
            i = n if end < 0 else end + len(m.group())
        elif _IDENTIFIER.match(c):
            name = _IDENTIFIER.match(text, i)
            end = name.end() if name else i + 1
            buf.append(text[i:end])
            i = end
        elif c == ";":
            statements.append("".join(buf))
            buf.clear()
            i += 1
        else:
            buf.append(c)
            i += 1
    statements.append("".join(buf))
    return statements, comments


def _opens_atomic_body(stripped: str) -> str | None:
    if _ROUTINE.match(stripped) is None:
        return None
    for found in _BEGIN_ATOMIC.finditer(stripped):
        before = stripped[: found.start()]
        if before.count("(") == before.count(")"):
            return stripped[found.end() :]
    return None


def _transaction_control(statements: Sequence[str]) -> bool:
    in_atomic_body = False
    for code in statements:
        stripped = code.strip()
        if not stripped:
            continue
        words = [w.upper() for w in _WORD.findall(stripped)]
        first = words[0] if words else ""
        if in_atomic_body:
            if words == ["END"]:
                in_atomic_body = False
            elif first in _TRANSACTION_WORDS:
                return True
            continue
        if stripped.startswith("\\"):
            return True
        second = words[1] if len(words) > 1 else ""
        if first in _TRANSACTION_WORDS or (first in {"START", "PREPARE"} and second == "TRANSACTION"):
            return True
        if "CONCURRENTLY" in words and first in {"CREATE", "DROP", "REINDEX", "REFRESH"}:
            return True
        body = _opens_atomic_body(stripped)
        if body is not None:
            in_atomic_body = [w.upper() for w in _WORD.findall(body)] != ["END"]
    return False


def check_migration_sql(text: str, *, file: str) -> None:
    """Reject non-transactional markers, transaction control, and CONCURRENTLY outside literals/comments."""
    statements, comments = _scan(text)
    if any(_NO_TRANSACTION_MARKER.search(comment) for comment in comments) or _transaction_control(
        statements
    ):
        raise _non_transactional(file)


def _checksum(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _build_error(file: str, reason: str) -> InternalError:
    return InternalError(
        ErrorCode.INTERNAL_ERROR,
        "migration chain cannot be built",
        details={"file": file, "reason": reason},
    )


def validate_chain(files: Sequence[MigrationFile]) -> None:
    """Build-time checks: transactional only, known module, unique and gap-free numbering from 0001."""
    seen: dict[int, MigrationFile] = {}
    for item in files:
        if item.transactional is not True:
            raise _non_transactional(item.filename)
        if item.module not in _MODULES:
            raise _build_error(item.filename, "unknown_module")
        if item.version in seen:
            raise _build_error(item.filename, "duplicate_version")
        seen[item.version] = item
    for expected, version in enumerate(sorted(seen), start=1):
        if version != expected:
            raise _build_error(seen[version].filename, "gap_in_numbering")


def discover_migrations(root: Traversable | Path | None = None) -> tuple[MigrationFile, ...]:
    """Numbered migration files in ``root`` (or packaged SQL dir), in version order."""
    directory: Traversable = (
        importlib.resources.files("planner.adapters.postgres.migrations.sql") if root is None else root
    )
    found: list[MigrationFile] = []
    for entry in directory.iterdir():
        name = entry.name
        if name in _IGNORED or entry.is_dir() or not name.endswith((".sql", ".py")):
            continue
        match = _FILE_NAME.match(name)
        if match is None or (match.group(4) and match.group(5) == "py"):
            raise _build_error(name, "bad_file_name")
        number, module, slug, data, extension = match.groups()
        data_bytes = entry.read_bytes()
        if extension == "py" and _NO_TRANSACTION_MARKER.search(data_bytes.decode("utf-8", errors="replace")):
            raise _non_transactional(name)
        kind: Literal["sql", "data_sql", "py"] = (
            "py" if extension == "py" else ("data_sql" if data else "sql")
        )
        found.append(MigrationFile(int(number), module, slug, kind, _checksum(data_bytes), True))
    found.sort(key=lambda item: item.version)
    validate_chain(found)
    return tuple(found)


def baseline_chain_sha256(history: Mapping[int, tuple[str, str]]) -> str:
    """Return the SHA-256 fingerprint of the baseline migration prefix ``1..BASELINE_VERSION``."""
    prefix = [(version, *history[version]) for version in range(1, BASELINE_VERSION + 1)]
    encoded = json.dumps(prefix, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def packaged_baseline(files: Sequence[MigrationFile] | None = None) -> BaselineFingerprint:
    """Compute the expected ``(epoch, chain_sha256)`` baseline fingerprint from packaged migrations."""
    resolved = discover_migrations() if files is None else files
    history = {item.version: (item.filename, item.checksum) for item in resolved}
    if not all(version in history for version in range(1, BASELINE_VERSION + 1)):
        raise _build_error(f"{BASELINE_VERSION:04d}", "baseline_prefix_incomplete")
    return BASELINE_EPOCH, baseline_chain_sha256(history)
