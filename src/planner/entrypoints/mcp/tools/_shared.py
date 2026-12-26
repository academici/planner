"""Shared helpers for planner MCP tools."""

from __future__ import annotations

import re

__all__ = ["writer_slug"]

_WRITER_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def writer_slug(raw: str) -> str:
    """Normalize an actor display name to satisfy ``ck_memory_entries__writer``."""
    slug = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
    if slug and not slug[0].isalpha():
        slug = f"w_{slug}"
    slug = slug[:32]
    return slug if _WRITER_RE.fullmatch(slug) else "stage_mcp"
