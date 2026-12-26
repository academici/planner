"""Shared constants for execution dispatch, leasing, stages, checks, and advance."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final
from uuid import UUID

from planner.modules.execution.domain.models import (
    AttemptState,
    StageState,
    TaskKind,
    TaskStatus,
)

CHECK_UUID_NS: Final = UUID("4e86a93f-9d60-4f88-9f97-4f8b92e15b4c")


ACTION_TO_STATUS: Mapping[str, TaskStatus] = {
    "run_stage": TaskStatus.EXECUTING,
    "accept": TaskStatus.ACCEPTED,
    "rework": TaskStatus.REWORK_REQUIRED,
    "create_followups": TaskStatus.AWAITING_DECISION,
    "new_attempt": TaskStatus.READY,
    "wait_for": TaskStatus.AWAITING_DECISION,
    "escalate": TaskStatus.AWAITING_DECISION,
    "fail": TaskStatus.FAILED,
    "integrate": TaskStatus.INTEGRATING,
    "done": TaskStatus.ACCEPTED,
}

ATTEMPT_STATE_TO_ORCH: Mapping[AttemptState, str] = {
    AttemptState.RUNNING: "running",
    AttemptState.SUCCEEDED: "completed",
    AttemptState.TIMED_OUT: "ownership_lost",
    AttemptState.FAILED: "abandoned",
    AttemptState.CANCELLED: "abandoned",
}

STAGE_STATE_TO_ORCH: Mapping[StageState, str] = {
    StageState.RUNNING: "running",
    StageState.SUCCEEDED: "completed",
    StageState.FAILED: "failed",
    StageState.CANCELLED: "interrupted",
    StageState.TIMED_OUT: "interrupted",
}

VALID_ORCH_OUTCOME_KINDS: Final = frozenset(
    {
        "success",
        "checks_failed",
        "checks_error",
        "checks_unknown",
        "manual_pending",
        "tree_changed",
        "verdict_green",
        "verdict_attention",
        "verdict_red",
        "question",
        "blocked",
        "write_scope_violation",
        "result_invalid",
        "runtime_error",
        "conflict",
        "approval_required",
        "outcome_unknown",
        "held",
        "accepted",
        "not_acceptable",
        "cancelled",
    }
)

AUTHORITATIVE_STATE_KEYS: Final = frozenset(
    {
        "run",
        "task",
        "attempt",
        "history",
        "output",
        "checks",
        "reviews",
        "open_requests",
        "gate",
        "run_retries_used",
    }
)

GATE_TASK_KINDS: Final = frozenset(
    {
        TaskKind.ITEM_GATE,
        TaskKind.PHASE_GATE,
        TaskKind.GROUP_REVIEW,
        TaskKind.PLAN_ACCEPTANCE,
    }
)
