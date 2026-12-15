"""PostgreSQL adapters of the execution repository ports (schema ``planner_execution``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.execution.governance_repos import (
    PostgresBudgetRepository,
    PostgresCarryForwardRepository,
    PostgresCheckExecutionRepository,
    PostgresInboxRepository,
    PostgresPlanAcceptanceRepository,
    PostgresReviewRepository,
)
from planner.adapters.postgres.execution.repositories import (
    PostgresAssignmentRepository,
    PostgresAttemptRepository,
    PostgresDecisionRecordRepository,
    PostgresExecutionBundleRepository,
    PostgresRunRepository,
    PostgresRunTaskRepository,
)
from planner.modules.execution.ports import (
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

__all__ = [
    "REPOSITORIES",
    "PostgresAssignmentRepository",
    "PostgresAttemptRepository",
    "PostgresBudgetRepository",
    "PostgresCarryForwardRepository",
    "PostgresCheckExecutionRepository",
    "PostgresDecisionRecordRepository",
    "PostgresExecutionBundleRepository",
    "PostgresInboxRepository",
    "PostgresPlanAcceptanceRepository",
    "PostgresReviewRepository",
    "PostgresRunRepository",
    "PostgresRunTaskRepository",
]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        RunRepository: PostgresRunRepository,
        ExecutionBundleRepository: PostgresExecutionBundleRepository,
        RunTaskRepository: PostgresRunTaskRepository,
        AttemptRepository: PostgresAttemptRepository,
        AssignmentRepository: PostgresAssignmentRepository,
        DecisionRecordRepository: PostgresDecisionRecordRepository,
        BudgetRepository: PostgresBudgetRepository,
        InboxRepository: PostgresInboxRepository,
        ReviewRepository: PostgresReviewRepository,
        CarryForwardRepository: PostgresCarryForwardRepository,
        CheckExecutionRepository: PostgresCheckExecutionRepository,
        PlanAcceptanceRepository: PostgresPlanAcceptanceRepository,
    }
)
