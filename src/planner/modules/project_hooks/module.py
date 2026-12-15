"""Manifest of the project_hooks module."""

from __future__ import annotations

from planner.kernel.module_manifest import ModuleManifest

from .permissions import PERMISSIONS
from .settings import SETTINGS_SECTIONS

__all__ = ["MODULE"]

MODULE = ModuleManifest(
    id="project_hooks",
    depends_on=("access", "workspace", "policy", "execution"),
    optional=False,
    db_schema=None,
    settings_sections=SETTINGS_SECTIONS,
    permissions=PERMISSIONS,
)
