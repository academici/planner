"""PostgreSQL adapters of the planning repository ports (planning §3, §6, §11; DDL ``0008``..``0029``).

``REPOSITORIES`` maps each implemented port to its factory over the unit-of-work connection; it is
merged with the core table by ``bootstrap.adapters.postgres_repository_table``.
"""

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.planning.agent_types import PostgresAgentTypeRepository
from planner.adapters.postgres.planning.counters import PostgresPlanCounters
from planner.adapters.postgres.planning.drafts import PostgresDraftRepository
from planner.adapters.postgres.planning.plans import PostgresPlanRepository
from planner.adapters.postgres.planning.queries import PostgresPlanningQueries
from planner.adapters.postgres.planning.revisions import PostgresRevisionRepository
from planner.modules.planning.ports import (
    AgentTypeRepository,
    DraftRepository,
    PlanCounters,
    PlanningQueries,
    PlanRepository,
    RevisionRepository,
)

__all__ = ["REPOSITORIES"]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        AgentTypeRepository: PostgresAgentTypeRepository,
        PlanRepository: PostgresPlanRepository,
        PlanCounters: PostgresPlanCounters,
        DraftRepository: PostgresDraftRepository,
        RevisionRepository: PostgresRevisionRepository,
        PlanningQueries: PostgresPlanningQueries,
    }
)
