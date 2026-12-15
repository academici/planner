"""Manifest of the execution module."""

from __future__ import annotations

from planner.kernel.module_manifest import ModuleManifest

from .domain import events
from .permissions import PERMISSIONS
from .ports import (
    AssignmentRepository,
    AttemptRepository,
    BudgetRepository,
    CarryForwardRepository,
    CheckExecutionRepository,
    DecisionRecordRepository,
    ExecutionBundleRepository,
    InboxRepository,
    PlanAcceptanceRepository,
    ReviewRepository,
    RunRepository,
    RunTaskRepository,
)
from .settings import SETTINGS_SECTIONS

__all__ = ["MODULE"]

MODULE = ModuleManifest(
    id="execution",
    depends_on=("access", "workspace", "artifacts", "planning", "policy", "context", "runtimes"),
    optional=False,
    db_schema="planner_execution",
    settings_sections=SETTINGS_SECTIONS,
    permissions=PERMISSIONS,
    repository_ports=(
        RunRepository,
        ExecutionBundleRepository,
        RunTaskRepository,
        AttemptRepository,
        AssignmentRepository,
        DecisionRecordRepository,
        BudgetRepository,
        InboxRepository,
        ReviewRepository,
        CarryForwardRepository,
        CheckExecutionRepository,
        PlanAcceptanceRepository,
    ),
    events=(
        events.RunStarted,
        events.TaskAssigned,
        events.StageStarted,
        events.StageResultRecorded,
        events.TaskAdvanced,
        events.LeaseExpired,
        events.TaskStalled,
        events.RunTimedOut,
        events.DecisionRequested,
        events.DecisionAnswered,
        events.PlanAccepted,
        events.ResultCarriedForward,
    ),
)
