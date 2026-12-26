"""Scheduling, leasing, fencing, stage execution, and ``orch_native.decide_advance`` facade."""

from __future__ import annotations

from planner.modules.execution.domain.orch_bridge import decide_advance
from planner.modules.planning.public import get_revision_specification

from .advance import advance_task
from .checks import manual_check_execution_id, stale_check_ids_for_task
from .leasing import claim_assignment, heartbeat_assignment, schedule_ready_tasks
from .stages import begin_stage, finalize_stage_context, record_stage_result

__all__ = [
    "advance_task",
    "begin_stage",
    "claim_assignment",
    "decide_advance",
    "finalize_stage_context",
    "get_revision_specification",
    "heartbeat_assignment",
    "manual_check_execution_id",
    "record_stage_result",
    "schedule_ready_tasks",
    "stale_check_ids_for_task",
]
