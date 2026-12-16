"""PostgreSQL adapters of the core repository ports (adapters §1.1).

``REPOSITORIES`` maps each core port to its factory over the unit-of-work connection. The idempotency and
audit adapters are not in this table: ``bootstrap.composition`` binds them with their own dependencies.
"""

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import psycopg

    REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]]

__all__ = ["REPOSITORIES"]

_REPOSITORIES_CACHE: list[Mapping[type, Callable[["psycopg.Connection"], object]]] = []


def __getattr__(name: str) -> object:
    if name != "REPOSITORIES":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if not _REPOSITORIES_CACHE:
        from planner.adapters.postgres.core.consumer_receipts import PostgresConsumerReceipts
        from planner.adapters.postgres.core.events_store import PostgresEventReader
        from planner.adapters.postgres.core.outbox import PostgresOutboxStore
        from planner.adapters.postgres.core.scopes import PostgresScopeRegistry, PostgresScopeTree
        from planner.application_bus.ports import ConsumerReceipts, EventReader, OutboxStore
        from planner.kernel.scopes import ScopeRegistry
        from planner.platform.config.store import ScopeTree

        _REPOSITORIES_CACHE.append(
            MappingProxyType(
                {
                    ConsumerReceipts: PostgresConsumerReceipts,
                    EventReader: PostgresEventReader,
                    OutboxStore: PostgresOutboxStore,
                    ScopeRegistry: PostgresScopeRegistry,
                    ScopeTree: PostgresScopeTree,
                }
            )
        )
    return _REPOSITORIES_CACHE[0]
