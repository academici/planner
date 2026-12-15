"""PostgreSQL adapters of the runtimes repository ports (schema ``planner_runtimes``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.runtimes.repositories import (
    PostgresCapabilityVerificationRepository,
    PostgresHostRuntimeRepository,
    PostgresModelCatalogRepository,
    PostgresProjectRuntimePolicyRepository,
)
from planner.modules.runtimes.ports import (
    CapabilityVerificationRepository,
    HostRuntimeRepository,
    ModelCatalogRepository,
    ProjectRuntimePolicyRepository,
)

__all__ = [
    "REPOSITORIES",
    "PostgresCapabilityVerificationRepository",
    "PostgresHostRuntimeRepository",
    "PostgresModelCatalogRepository",
    "PostgresProjectRuntimePolicyRepository",
]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        HostRuntimeRepository: PostgresHostRuntimeRepository,
        CapabilityVerificationRepository: PostgresCapabilityVerificationRepository,
        ModelCatalogRepository: PostgresModelCatalogRepository,
        ProjectRuntimePolicyRepository: PostgresProjectRuntimePolicyRepository,
    }
)
