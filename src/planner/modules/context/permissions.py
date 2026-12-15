"""Permission catalog subset owned by the context module."""

from __future__ import annotations

PERMISSIONS: frozenset[str] = frozenset({"context.assemble", "context.read", "context.research"})

__all__ = ["PERMISSIONS"]
