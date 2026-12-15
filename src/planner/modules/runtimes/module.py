"""Manifest of the runtimes module."""

from __future__ import annotations

from planner.kernel.module_manifest import ModuleManifest

from .domain import events
from .permissions import PERMISSIONS
from .ports import (
    CapabilityVerificationRepository,
    HostRuntimeRepository,
    ModelCatalogRepository,
    ProjectRuntimePolicyRepository,
)
from .settings import SETTINGS_SECTIONS

__all__ = ["MODULE"]

MODULE = ModuleManifest(
    id="runtimes",
    depends_on=("access", "workspace"),
    optional=False,
    db_schema="planner_runtimes",
    settings_sections=SETTINGS_SECTIONS,
    permissions=PERMISSIONS,
    repository_ports=(
        HostRuntimeRepository,
        CapabilityVerificationRepository,
        ModelCatalogRepository,
        ProjectRuntimePolicyRepository,
    ),
    events=(
        events.HostRuntimesRecorded,
        events.CapabilityVerificationRecorded,
    ),
)
