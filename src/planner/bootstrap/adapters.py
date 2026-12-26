"""Repository factory tables for memory and PostgreSQL backends."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib import import_module
from types import MappingProxyType
from typing import Any, cast

from planner.adapters.memory import (
    CONTEXT_REPOSITORIES,
    EXECUTION_REPOSITORIES,
    POLICY_REPOSITORIES,
    RUNTIMES_REPOSITORIES,
)
from planner.adapters.memory.access import REPOSITORIES as ACCESS_REPOSITORIES
from planner.adapters.memory.artifacts import REPOSITORIES as ARTIFACTS_REPOSITORIES
from planner.adapters.memory.config_store import MemoryConfigStore
from planner.adapters.memory.core import REPOSITORIES as CORE_REPOSITORIES
from planner.adapters.memory.core.state import MemoryBackendState
from planner.adapters.memory.extensions import EXTENSIONS_MEMORY_REPOSITORIES
from planner.adapters.memory.knowledge import KNOWLEDGE_MEMORY_REPOSITORIES
from planner.adapters.memory.planning import PLANNING_MEMORY_REPOSITORIES
from planner.adapters.memory.settings import REPOSITORIES as SETTINGS_REPOSITORIES
from planner.adapters.memory.uow import MemoryRepoFactories
from planner.adapters.memory.workspace import REPOSITORIES as WORKSPACE_REPOSITORIES
from planner.platform.config.store import ConfigStore

__all__ = [
    "memory_repository_table",
    "postgres_repository_table",
]


def memory_repository_table(
    extra: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType({}),
) -> MemoryRepoFactories:
    """Merge all in-memory repository factories for control-plane composition."""
    merged: dict[type, Callable[[MemoryBackendState], object]] = {}
    for table in (
        CORE_REPOSITORIES,
        {ConfigStore: MemoryConfigStore},
        ACCESS_REPOSITORIES,
        SETTINGS_REPOSITORIES,
        WORKSPACE_REPOSITORIES,
        ARTIFACTS_REPOSITORIES,
        POLICY_REPOSITORIES,
        RUNTIMES_REPOSITORIES,
        CONTEXT_REPOSITORIES,
        EXECUTION_REPOSITORIES,
        EXTENSIONS_MEMORY_REPOSITORIES,
        PLANNING_MEMORY_REPOSITORIES,
        KNOWLEDGE_MEMORY_REPOSITORIES,
        extra,
    ):
        merged.update(table)
    return MappingProxyType(merged)


def postgres_repository_table() -> Mapping[type, Callable[[Any], object]]:
    """Lazily assemble PostgreSQL repository factories (requires psycopg at runtime)."""
    from planner.adapters.postgres.config_store import PostgresConfigStore

    adapter_modules = (
        "planner.adapters.postgres.core",
        "planner.adapters.postgres.access",
        "planner.adapters.postgres.settings",
        "planner.adapters.postgres.workspace",
        "planner.adapters.postgres.artifacts",
        "planner.adapters.postgres.policy",
        "planner.adapters.postgres.extensions",
        "planner.adapters.postgres.runtimes",
        "planner.adapters.postgres.planning",
        "planner.adapters.postgres.context",
        "planner.adapters.postgres.execution",
        "planner.adapters.postgres.knowledge",
        "planner.adapters.postgres.learning",
        "planner.adapters.postgres.exports",
    )
    merged: dict[type, Callable[[Any], object]] = {ConfigStore: PostgresConfigStore}
    for mod_name in adapter_modules:
        mod = import_module(mod_name)
        table = cast("Mapping[type, Callable[[Any], object]]", mod.REPOSITORIES)
        merged.update(table)
    return MappingProxyType(merged)
