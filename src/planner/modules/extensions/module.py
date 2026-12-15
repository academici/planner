"""Manifest of the lightweight extensions module."""

from __future__ import annotations

from planner.kernel.module_manifest import ModuleManifest

from .application.registry import COMMANDS, QUERIES
from .application.subscribers import SUBSCRIBERS
from .domain import events
from .permissions import PERMISSIONS
from .ports import (
    PackRepository,
    PinnedResourceRepository,
    QuarantineRepository,
    ResourceRepository,
)

__all__ = ["MODULE"]

MODULE = ModuleManifest(
    id="extensions",
    depends_on=("access", "workspace"),
    optional=False,
    db_schema="planner_extensions",
    settings_sections=("extensions",),
    permissions=PERMISSIONS,
    repository_ports=(
        PackRepository,
        ResourceRepository,
        QuarantineRepository,
        PinnedResourceRepository,
    ),
    gateway_ports=(),
    commands=COMMANDS,
    queries=QUERIES,
    subscribers=SUBSCRIBERS,
    host_operations=(),
    events=(
        events.PackInstalled,
        events.PackVersionUninstalled,
        events.ResourceVersionAdded,
        events.ResourceQuarantined,
        events.ResourceReleased,
    ),
)
