"""Runtimes domain: capabilities, catalogs, host registry, and ``orch_native.route_role`` bridge."""

from __future__ import annotations

from .capability import (
    Capability,
    CapabilityStatus,
    CapabilityVerificationRecord,
    RuntimeCapabilities,
    SelfLoad,
    SelfLoadKind,
    SelfLoadView,
)
from .catalog import (
    ConfigMode,
    Effort,
    HostRouting,
    ModelCatalog,
    ModelClass,
    ModelEntry,
    ModelStatus,
    RoleRoutingRule,
    RouteConfig,
    RouteKey,
    RuntimeCatalogSection,
    RuntimeInstallation,
)
from .host_registry import HostModelAvailability, HostRuntimeRecord, ProjectRuntimePolicy
from .orch_abi import call_orch_fn, load_orch_fn, translate_orch_error
from .orch_bridge import (
    RouteAdmission,
    RouteDecision,
    RouteRejection,
    RouteRequest,
    route_role,
    route_role_raw,
)

__all__ = [
    "Capability",
    "CapabilityStatus",
    "CapabilityVerificationRecord",
    "ConfigMode",
    "Effort",
    "HostModelAvailability",
    "HostRouting",
    "HostRuntimeRecord",
    "ModelCatalog",
    "ModelClass",
    "ModelEntry",
    "ModelStatus",
    "ProjectRuntimePolicy",
    "RoleRoutingRule",
    "RouteAdmission",
    "RouteConfig",
    "RouteDecision",
    "RouteKey",
    "RouteRejection",
    "RouteRequest",
    "RuntimeCapabilities",
    "RuntimeCatalogSection",
    "RuntimeInstallation",
    "SelfLoad",
    "SelfLoadKind",
    "SelfLoadView",
    "call_orch_fn",
    "load_orch_fn",
    "route_role",
    "route_role_raw",
    "translate_orch_error",
]
