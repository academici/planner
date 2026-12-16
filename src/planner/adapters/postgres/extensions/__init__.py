"""PostgreSQL adapters of the lightweight extensions module."""

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.extensions.repositories import (
    PostgresPackRepository,
    PostgresPinnedResourceRepository,
    PostgresQuarantineRepository,
    PostgresResourceRepository,
)
from planner.modules.extensions.ports import (
    PackRepository,
    PinnedResourceRepository,
    QuarantineRepository,
    ResourceRepository,
)

__all__ = [
    "REPOSITORIES",
    "PostgresPackRepository",
    "PostgresPinnedResourceRepository",
    "PostgresQuarantineRepository",
    "PostgresResourceRepository",
]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        PackRepository: PostgresPackRepository,
        ResourceRepository: PostgresResourceRepository,
        QuarantineRepository: PostgresQuarantineRepository,
        PinnedResourceRepository: PostgresPinnedResourceRepository,
    }
)
