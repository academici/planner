"""The stable import surface of ``planner.plugins``."""

from __future__ import annotations

from typing import Final

from planner.kernel.clock import Clock
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PlannerError
from planner.kernel.outcomes import Diagnostic, Severity

from .manifest import (
    CONTROL_PLANE_COMPONENT_KINDS,
    PLUGIN_ID_PATTERN,
    ComponentKind,
    ComponentSpec,
    PluginContext,
    PluginManifest,
    Side,
    requires_planner_matches,
    validate_manifest,
)

__all__ = [
    "API_VERSION",
    "CONTROL_PLANE_COMPONENT_KINDS",
    "PLUGIN_ID_PATTERN",
    "Clock",
    "ComponentKind",
    "ComponentSpec",
    "Diagnostic",
    "ErrorCode",
    "PlannerError",
    "PluginContext",
    "PluginManifest",
    "Severity",
    "Side",
    "requires_planner_matches",
    "validate_manifest",
]

API_VERSION: Final = 1
