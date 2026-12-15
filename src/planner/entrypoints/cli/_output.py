"""CLI JSON envelope, human table, and redacted output rendering."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from planner.kernel.errors import PlannerError
from planner.kernel.json_types import JsonValue
from planner.platform.logging.redaction import Redactor

from ._context import CliContext
from ._errors import exit_code_for

__all__ = [
    "CLI_ENVELOPE_SCHEMA",
    "kv_lines",
    "render",
    "render_error",
    "render_table",
    "safe_text",
    "to_jsonable",
]

CLI_ENVELOPE_SCHEMA = "urn:planner:cli:envelope:v1"


def safe_text(ctx: CliContext, value: object) -> str:
    """Redact ``value`` before it reaches terminal output."""
    return ctx.redactor.text(str(value))


def to_jsonable(value: Any, *, redactor: Redactor | None = None) -> JsonValue:  # noqa: PLR0911 -- recursive JSON normalization
    """Convert dataclasses, UUIDs, datetimes, Paths, and mappings to redacted JSON values."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redactor.text(value) if redactor is not None else value
    if isinstance(value, (UUID, Path)):
        text = str(value)
        return redactor.text(text) if redactor is not None else text
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "to_json") and callable(value.to_json):
        return to_jsonable(value.to_json(), redactor=redactor)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: to_jsonable(getattr(value, field.name), redactor=redactor)
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {
            (redactor.text(str(k)) if redactor is not None else str(k)): to_jsonable(v, redactor=redactor)
            for k, v in cast("Mapping[Any, Any]", value).items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(item, redactor=redactor) for item in cast("Iterable[Any]", value)]
    text = str(value)
    return redactor.text(text) if redactor is not None else text


def kv_lines(ctx: CliContext, pairs: Iterable[tuple[object, object]]) -> list[str]:
    """Format aligned ``key: value`` lines with redaction."""
    items = [(safe_text(ctx, k), safe_text(ctx, v)) for k, v in pairs]
    if not items:
        return []
    width = max(len(k) for k, _ in items)
    return [f"{k:<{width}}  {v}" for k, v in items]


def render_table(ctx: CliContext, headers: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    """Render a plain aligned table with redaction."""
    clean_headers = [safe_text(ctx, h) for h in headers]
    clean_rows = [[safe_text(ctx, cell) for cell in row] for row in rows]
    widths = [len(h) for h in clean_headers]
    for row in clean_rows:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], len(cell))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(clean_headers))]
    lines.append("  ".join("-" * widths[i] for i in range(len(clean_headers))))
    lines.extend(
        "  ".join((row[i] if i < len(row) else "").ljust(widths[i]) for i in range(len(widths)))
        for row in clean_rows
    )
    return lines


def render[T](
    ctx: CliContext,
    payload: T,
    *,
    command: str,
    human: Callable[[T], str | Sequence[str]] | None = None,
    essential: Callable[[T], str] | None = None,
    exit_code: int = 0,
) -> int:
    """Render a successful command outcome to ``stdout`` as JSON, quiet text, or human lines."""
    if ctx.json:
        envelope = {
            "schema": CLI_ENVELOPE_SCHEMA,
            "ok": True,
            "command": command,
            "request_id": ctx.request_id,
            "data": to_jsonable(payload, redactor=ctx.redactor),
        }
        ctx.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")
        return exit_code
    if ctx.quiet and essential is not None:
        line = safe_text(ctx, essential(payload))
        if line:
            ctx.stdout.write(line + "\n")
        return exit_code
    if human is not None:
        rendered = human(payload)
        if isinstance(rendered, str):
            if rendered:
                ctx.stdout.write(safe_text(ctx, rendered) + "\n")
        else:
            for line in rendered:
                ctx.stdout.write(safe_text(ctx, line) + "\n")
        return exit_code
    jsonable = to_jsonable(payload, redactor=ctx.redactor)
    if isinstance(jsonable, Mapping):
        for line in kv_lines(ctx, cast("Mapping[object, object]", jsonable).items()):
            ctx.stdout.write(line + "\n")
    else:
        ctx.stdout.write(json.dumps(jsonable, ensure_ascii=False, indent=2) + "\n")
    return exit_code


def render_error(
    ctx: CliContext,
    error: PlannerError,
    *,
    command: str,
) -> int:
    """Render a structured ``PlannerError`` to ``stdout`` (``--json``) or ``stderr``."""
    code = exit_code_for(error)
    redacted_msg = ctx.redactor.text(error.message)
    redacted_details = ctx.redactor.document(dict(error.details))
    if ctx.json:
        envelope = {
            "schema": CLI_ENVELOPE_SCHEMA,
            "ok": False,
            "command": command,
            "request_id": ctx.request_id,
            "error": {
                "code": error.code.value,
                "category": error.category.value,
                "message": redacted_msg,
                "details": redacted_details,
                "retryable": error.retryable,
            },
        }
        ctx.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")
        return code
    ctx.stderr.write(f"error[{error.code.value}]: {redacted_msg}\n")
    if isinstance(redacted_details, Mapping) and "hint" in redacted_details:
        ctx.stderr.write(f"hint: {redacted_details['hint']}\n")
    return code
