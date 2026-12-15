"""Manifest of the context module."""

from __future__ import annotations

from planner.kernel.module_manifest import ModuleManifest

from .domain import events
from .permissions import PERMISSIONS
from .ports import ContextManifestRepository
from .settings import SETTINGS_SECTIONS

__all__ = ["MODULE"]

MODULE = ModuleManifest(
    id="context",
    depends_on=("access", "workspace", "artifacts", "planning"),
    optional=False,
    db_schema="planner_context",
    settings_sections=SETTINGS_SECTIONS,
    permissions=PERMISSIONS,
    repository_ports=(ContextManifestRepository,),
    events=(
        events.ContextDraftAssembled,
        events.ContextManifestFinalized,
    ),
)
