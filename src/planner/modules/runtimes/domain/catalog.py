"""Model catalog, runtime installation, and routing configuration wire models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = [
    "ConfigMode",
    "Effort",
    "HostRouting",
    "ModelCatalog",
    "ModelClass",
    "ModelEntry",
    "ModelStatus",
    "RoleRoutingRule",
    "RouteConfig",
    "RouteKey",
    "RuntimeCatalogSection",
    "RuntimeInstallation",
]


class ModelStatus(StrEnum):
    CONFIRMED = "confirmed"
    UNVERIFIED = "unverified"
    DEPRECATED = "deprecated"


class ModelClass(StrEnum):
    FAST = "fast"
    IMPLEMENTATION = "implementation"
    REVIEW = "review"
    REASONING = "reasoning"
    FRONTIER = "frontier"


class Effort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    MAX = "max"


class ConfigMode(StrEnum):
    ISOLATED = "isolated"
    INHERIT = "inherit"


@dataclass(frozen=True, slots=True)
class ModelEntry:
    id: str
    runtime_id: str
    classes: frozenset[ModelClass]
    context_window_tokens: int
    status: ModelStatus = ModelStatus.CONFIRMED

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "runtime_id": self.runtime_id,
            "classes": sorted(cls.value for cls in self.classes),
            "context_window_tokens": self.context_window_tokens,
            "status": self.status.value,
        }


@dataclass(frozen=True, slots=True)
class RuntimeCatalogSection:
    runtime_id: str
    class_selectors: Mapping[str, tuple[str, ...]]
    effort_selectors: Mapping[str, str]
    models: tuple[ModelEntry, ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "class_selectors",
            {k: tuple(v) for k, v in self.class_selectors.items()},
        )
        object.__setattr__(self, "effort_selectors", dict(self.effort_selectors))

    def to_wire(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "class_selectors": {k: list(v) for k, v in self.class_selectors.items()},
            "effort_selectors": dict(self.effort_selectors),
            "models": [model.to_wire() for model in self.models],
        }


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    catalog_version: str
    digest: str
    runtimes: Mapping[str, RuntimeCatalogSection]

    def __post_init__(self) -> None:
        object.__setattr__(self, "runtimes", dict(self.runtimes))

    def to_wire(self) -> dict[str, Any]:
        return {
            "catalog_version": self.catalog_version,
            "digest": self.digest,
            "runtimes": {rid: section.to_wire() for rid, section in self.runtimes.items()},
        }


@dataclass(frozen=True, slots=True)
class RouteKey:
    runtime_id: str
    model_id: str
    effort: str

    def to_wire(self) -> dict[str, str]:
        return {
            "runtime_id": self.runtime_id,
            "model_id": self.model_id,
            "effort": self.effort,
        }


@dataclass(frozen=True, slots=True)
class RoleRoutingRule:
    primary: RouteKey
    fallbacks: tuple[RouteKey, ...] = ()

    def to_wire(self) -> dict[str, Any]:
        return {
            "primary": self.primary.to_wire(),
            "fallbacks": [fb.to_wire() for fb in self.fallbacks],
        }


@dataclass(frozen=True, slots=True)
class RouteConfig:
    allowed: tuple[str, ...]
    preference: tuple[str, ...]
    role_routing: Mapping[str, RoleRoutingRule] = field(default_factory=dict[str, RoleRoutingRule])
    degraded_allow: tuple[str, ...] = ()
    config_isolation_required: bool = True
    unknown_model: str = "warn"

    def __post_init__(self) -> None:
        object.__setattr__(self, "role_routing", dict(self.role_routing))

    def to_wire(self) -> dict[str, Any]:
        return {
            "allowed": list(self.allowed),
            "preference": list(self.preference),
            "role_routing": {role: rule.to_wire() for role, rule in self.role_routing.items()},
            "degraded_allow": list(self.degraded_allow),
            "config_isolation_required": self.config_isolation_required,
            "unknown_model": self.unknown_model,
        }


@dataclass(frozen=True, slots=True)
class RuntimeInstallation:
    host_id: str
    runtime_id: str
    auth_state: str = "ok"
    adapter_version: str | None = None

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "host_id": self.host_id,
            "runtime_id": self.runtime_id,
            "auth_state": self.auth_state,
        }
        if self.adapter_version is not None:
            payload["adapter_version"] = self.adapter_version
        return payload


@dataclass(frozen=True, slots=True)
class HostRouting:
    offers: tuple[RouteKey, ...] = ()
    substitutions: tuple[tuple[RouteKey, RouteKey], ...] = ()

    def to_wire(self) -> dict[str, Any]:
        return {
            "offers": [offer.to_wire() for offer in self.offers],
            "substitutions": [[src.to_wire(), dst.to_wire()] for src, dst in self.substitutions],
        }
