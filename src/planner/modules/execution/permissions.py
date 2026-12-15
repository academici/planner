"""Permission catalog subset owned by the execution module."""

from __future__ import annotations

PERMISSIONS: frozenset[str] = frozenset(
    {
        "run.read",
        "run.start",
        "run.control",
        "inbox.read",
        "inbox.answer",
        "check.verdict",
        "deviation.accept",
        "integration.read",
        "integration.apply",
    }
)

__all__ = ["PERMISSIONS"]
