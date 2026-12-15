"""Composition root and lifecycle utilities for planner."""

from .adapters import memory_repository_table, postgres_repository_table
from .composition import App, StaticTokenPepper, build_app, build_memory_app, token_authenticator
from .lifecycle import InMemoryEventWakeups, parse_bind
from .modules import MANIFESTS, select_modules, topological_order
from .plugins import LoadedPlugin, discover_plugins
from .schema_loader import build_schema_registry

__all__ = [
    "MANIFESTS",
    "App",
    "InMemoryEventWakeups",
    "LoadedPlugin",
    "StaticTokenPepper",
    "build_app",
    "build_memory_app",
    "build_schema_registry",
    "discover_plugins",
    "memory_repository_table",
    "parse_bind",
    "postgres_repository_table",
    "select_modules",
    "token_authenticator",
    "topological_order",
]
