"""PostgreSQL adapters of the policy repository ports (DDL ``0001_planner_baseline``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.policy.approvals import PostgresApprovalRepository
from planner.adapters.postgres.policy.audit import PostgresDecisionAuditRepository
from planner.adapters.postgres.policy.intents import PostgresToolIntentRepository
from planner.modules.policy.ports import ApprovalRepository, DecisionAuditRepository, ToolIntentRepository

__all__ = [
    "REPOSITORIES",
    "PostgresApprovalRepository",
    "PostgresDecisionAuditRepository",
    "PostgresToolIntentRepository",
]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        ToolIntentRepository: PostgresToolIntentRepository,
        ApprovalRepository: PostgresApprovalRepository,
        DecisionAuditRepository: PostgresDecisionAuditRepository,
    }
)
