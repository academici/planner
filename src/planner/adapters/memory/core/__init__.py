"""Memory adapters of the core repository ports (adapters §2.1).

``REPOSITORIES`` maps each core port to its factory over the backend state; ``InMemoryBackend`` merges it
with the tables of the module adapters. ``ConfigStore`` is not here: ``adapters/memory/config_store.py``
owns it.
"""

from collections.abc import Callable, Mapping
from types import MappingProxyType

from planner.adapters.memory.core.audit import MemoryAuditLog, MemoryConsumerReceipts
from planner.adapters.memory.core.events import MemoryEventReader
from planner.adapters.memory.core.idempotency import MemoryIdempotencyStore
from planner.adapters.memory.core.outbox import MemoryOutboxStore
from planner.adapters.memory.core.scopes import MemoryScopeRegistry, MemoryScopeTree
from planner.adapters.memory.core.state import MemoryBackendState
from planner.application_bus.ports import (
    AuditLog,
    ConsumerReceipts,
    EventReader,
    IdempotencyStore,
    OutboxStore,
)
from planner.kernel.scopes import ScopeRegistry
from planner.platform.config.store import ScopeTree

__all__ = ["REPOSITORIES"]

REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        AuditLog: MemoryAuditLog,
        ConsumerReceipts: MemoryConsumerReceipts,
        EventReader: MemoryEventReader,
        IdempotencyStore: MemoryIdempotencyStore,
        OutboxStore: MemoryOutboxStore,
        ScopeRegistry: MemoryScopeRegistry,
        ScopeTree: MemoryScopeTree,
    }
)
