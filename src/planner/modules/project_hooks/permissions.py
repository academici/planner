"""Permission catalog subset owned by the project_hooks module."""

from __future__ import annotations

PERMISSIONS: frozenset[str] = frozenset({"hook.manage", "run.read"})

__all__ = ["PERMISSIONS"]
