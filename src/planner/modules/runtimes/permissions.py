"""Permission catalog subset owned by the runtimes module."""

from __future__ import annotations

PERMISSIONS: frozenset[str] = frozenset({"runtime.read", "runtime.manage"})

__all__ = ["PERMISSIONS"]
