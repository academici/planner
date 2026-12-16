"""PostgreSQL adapters of the settings repository ports (settings §A.3, §A.11).

``REPOSITORIES`` maps each settings port to its factory over the unit-of-work connection; it is merged with
the core table by ``bootstrap.adapters.postgres_repository_table``. ``PostgresConfigStore`` is re-exported
from ``adapters/postgres/config_store.py``; ``ScopeTree`` comes with the core table.
"""

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.config_store import PostgresConfigStore
from planner.adapters.postgres.settings.repositories import (
    PostgresConfigEntryRepository,
    PostgresConfigGenerationCounter,
    PostgresConfigHistoryRepository,
)
from planner.modules.settings.ports import (
    ConfigEntryRepository,
    ConfigGenerationCounter,
    ConfigHistoryRepository,
)

__all__ = [
    "REPOSITORIES",
    "PostgresConfigEntryRepository",
    "PostgresConfigGenerationCounter",
    "PostgresConfigHistoryRepository",
    "PostgresConfigStore",
]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        ConfigEntryRepository: PostgresConfigEntryRepository,
        ConfigHistoryRepository: PostgresConfigHistoryRepository,
        ConfigGenerationCounter: PostgresConfigGenerationCounter,
    }
)
