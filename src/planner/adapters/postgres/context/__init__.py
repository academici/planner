"""PostgreSQL adapters of the context repository ports (schema ``planner_context``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

import psycopg

from planner.adapters.postgres.context.repositories import PostgresContextManifestRepository
from planner.modules.context.ports import ContextManifestRepository

__all__ = ["REPOSITORIES", "PostgresContextManifestRepository"]

REPOSITORIES: Mapping[type, Callable[[psycopg.Connection], object]] = MappingProxyType(
    {
        ContextManifestRepository: PostgresContextManifestRepository,
    }
)
