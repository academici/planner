"""Domain exports of the project_hooks module."""

from __future__ import annotations

from .rules import (
    MAX_SESSION_CONTEXT_BYTES,
    HookMode,
    HookSurface,
    HookVerdict,
    ProjectHookDecision,
    RunReport,
    build_run_report,
    build_session_context,
    evaluate_host_hook,
    evaluate_plan_guard,
    evaluate_review_gate,
)

__all__ = [
    "MAX_SESSION_CONTEXT_BYTES",
    "HookMode",
    "HookSurface",
    "HookVerdict",
    "ProjectHookDecision",
    "RunReport",
    "build_run_report",
    "build_session_context",
    "evaluate_host_hook",
    "evaluate_plan_guard",
    "evaluate_review_gate",
]
