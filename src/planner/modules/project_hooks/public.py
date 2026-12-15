"""Public facade of the project_hooks module."""

from __future__ import annotations

from .application import (
    check_plan_guard,
    check_review_gate,
    generate_run_report,
    render_session_context,
)
from .domain import (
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
    "check_plan_guard",
    "check_review_gate",
    "evaluate_host_hook",
    "evaluate_plan_guard",
    "evaluate_review_gate",
    "generate_run_report",
    "render_session_context",
]
