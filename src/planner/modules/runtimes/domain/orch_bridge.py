"""PyO3 bridge to ``orch_native.route_role`` (Rust ``orch-engine``).

Zero Python routing logic: every role route decision delegates exclusively to
``orch_native.route_role``, failing closed with ``CapabilityUnavailable`` if ``orch_native`` is absent.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    CapabilityUnavailable,
    Conflict,
    Forbidden,
    InternalError,
    NotFound,
    PlannerError,
    PreconditionFailed,
    ValidationFailed,
)

from .capability import Capability, RuntimeCapabilities
from .catalog import (
    ConfigMode,
    Effort,
    HostRouting,
    ModelCatalog,
    ModelClass,
    RouteConfig,
    RouteKey,
    RuntimeInstallation,
)

__all__ = [
    "RouteAdmission",
    "RouteDecision",
    "RouteRejection",
    "RouteRequest",
    "route_role",
    "route_role_raw",
]

type _RouteRoleFn = Callable[
    [
        Mapping[str, Any],
        Mapping[str, Any],
        Mapping[str, Any],
        Mapping[str, Mapping[str, Any]],
        Mapping[str, Mapping[str, Any]],
        Iterable[str],
        Mapping[str, Any] | None,
    ],
    Mapping[str, Any],
]


@dataclass(frozen=True, slots=True)
class RouteAdmission:
    requested: str
    operation: str
    min_class: ModelClass
    min_effort: Effort
    class_sources: tuple[str, ...] = ("task",)
    required_capabilities: tuple[Capability, ...] = (Capability.HEADLESS_EXECUTION,)
    resume: str = "never"
    prefer_route: RouteKey | None = None
    notes: tuple[str, ...] = ()

    def to_wire(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "operation": self.operation,
            "min_class": self.min_class.value,
            "min_effort": self.min_effort.value,
            "class_sources": list(self.class_sources),
            "required_capabilities": [cap.value for cap in self.required_capabilities],
            "resume": self.resume,
            "prefer_route": None if self.prefer_route is None else self.prefer_route.to_wire(),
            "notes": list(self.notes),
        }


@dataclass(frozen=True, slots=True)
class RouteRequest:
    role: str
    required_capabilities: frozenset[Capability]
    optional_capabilities: frozenset[Capability] = frozenset()
    model_class: ModelClass = ModelClass.IMPLEMENTATION
    effort: Effort = Effort.MEDIUM
    explicit_runtime: str | None = None
    explicit_model: str | None = None
    host_id: str | None = None
    admission: RouteAdmission | None = None
    config_mode: ConfigMode = ConfigMode.ISOLATED
    excluded_routes: tuple[tuple[str, str | None], ...] = ()
    network_read_only: bool = False
    policy_profile: str | None = None

    def to_wire(self) -> dict[str, Any]:
        admission = self.admission or RouteAdmission(
            requested="new_implementation",
            operation="new_implementation",
            min_class=self.model_class,
            min_effort=self.effort,
            required_capabilities=tuple(sorted(self.required_capabilities, key=lambda c: c.value)),
        )
        return {
            "role": self.role,
            "required_capabilities": sorted(cap.value for cap in self.required_capabilities),
            "optional_capabilities": sorted(cap.value for cap in self.optional_capabilities),
            "model_class": self.model_class.value,
            "effort": self.effort.value,
            "explicit_runtime": self.explicit_runtime,
            "explicit_model": self.explicit_model,
            "host_id": self.host_id,
            "admission": admission.to_wire(),
            "config_mode": self.config_mode.value,
            "excluded_routes": [[rt, model] for rt, model in self.excluded_routes],
            "network_read_only": self.network_read_only,
            "policy_profile": self.policy_profile,
        }


@dataclass(frozen=True, slots=True)
class RouteRejection:
    runtime_id: str
    model: str | None
    source: str
    reason: str
    detail: str


@dataclass(frozen=True, slots=True)
class RouteDecision:
    runtime_id: str
    model: str
    model_class: str
    effort: str
    effort_flag: str
    source: str
    degraded: tuple[str, ...]
    rejected: tuple[RouteRejection, ...]
    catalog_digest: str
    operation: str
    config_mode: str
    context_window_tokens: int
    degraded_details: tuple[str, ...]
    requested_route: RouteKey
    raw: Mapping[str, Any] = field(default_factory=dict[str, Any])


def _load_route_role() -> _RouteRoleFn:
    try:
        mod = import_module("orch_native")
    except ModuleNotFoundError as exc:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "orch_native (academici-orch) is required for role routing",
            details={"reason": "orch_native_unavailable"},
        ) from exc
    fn = getattr(mod, "route_role", None)
    if not callable(fn):
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "orch_native.route_role is not callable",
            details={"reason": "orch_native_invalid"},
        )
    return cast("_RouteRoleFn", fn)


def _error_code_from_wire(raw_code: object, fallback: ErrorCode) -> ErrorCode:
    if isinstance(raw_code, str):
        try:
            return ErrorCode(raw_code)
        except ValueError:
            return fallback
    return fallback


def _translate_orch_error(exc: Exception) -> PlannerError:
    envelope_obj = getattr(exc, "envelope", None)
    if not isinstance(envelope_obj, Mapping):
        return InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.route_role raised an unexpected error",
            details={"error_type": type(exc).__name__},
        )
    envelope = cast("Mapping[str, Any]", envelope_obj)
    category = str(envelope.get("category", "internal"))
    message = str(envelope.get("message", str(exc))) or "orch route_role error"
    raw_details = envelope.get("details")
    details: dict[str, Any] | None = (
        dict(cast("Mapping[str, Any]", raw_details)) if isinstance(raw_details, Mapping) else None
    )
    raw_code = envelope.get("code")
    if category == "validation":
        return ValidationFailed(
            _error_code_from_wire(raw_code, ErrorCode.SCHEMA_INVALID), message, details=details
        )
    if category == "conflict":
        return Conflict(_error_code_from_wire(raw_code, ErrorCode.VERSION_CONFLICT), message, details=details)
    if category == "precondition":
        return PreconditionFailed(
            _error_code_from_wire(raw_code, ErrorCode.INVALID_TRANSITION), message, details=details
        )
    if category == "forbidden":
        return Forbidden(_error_code_from_wire(raw_code, ErrorCode.FORBIDDEN), message, details=details)
    if category == "not_found":
        return NotFound(_error_code_from_wire(raw_code, ErrorCode.NOT_FOUND), message, details=details)
    if category == "capability":
        return CapabilityUnavailable(
            _error_code_from_wire(raw_code, ErrorCode.CAPABILITY_UNAVAILABLE), message, details=details
        )
    return InternalError(_error_code_from_wire(raw_code, ErrorCode.INTERNAL_ERROR), message, details=details)


def route_role_raw(
    request: Mapping[str, Any],
    config: Mapping[str, Any],
    catalog: Mapping[str, Any],
    capabilities: Mapping[str, Mapping[str, Any]],
    installations: Mapping[str, Mapping[str, Any]],
    registered: Iterable[str],
    host: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Call ``orch_native.route_role`` directly and translate native errors."""
    fn = _load_route_role()
    try:
        result = fn(request, config, catalog, capabilities, installations, list(registered), host)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc) from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.route_role failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
    if not isinstance(result, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.route_role returned a non-mapping result",
        )
    return dict(result)


def route_role(
    *,
    request: RouteRequest,
    config: RouteConfig,
    catalog: ModelCatalog,
    capabilities: Mapping[str, RuntimeCapabilities],
    installations: Mapping[str, RuntimeInstallation],
    registered: Iterable[str],
    host: HostRouting | None = None,
) -> RouteDecision:
    """Compute an authoritative role route strictly via ``orch_native.route_role``."""
    raw = route_role_raw(
        request=request.to_wire(),
        config=config.to_wire(),
        catalog=catalog.to_wire(),
        capabilities={rid: cap.to_wire() for rid, cap in capabilities.items()},
        installations={rid: inst.to_wire() for rid, inst in installations.items()},
        registered=list(registered),
        host=None if host is None else host.to_wire(),
    )
    req_route = cast("Mapping[str, Any]", raw["requested_route"])
    rejected_raw = cast("list[Mapping[str, Any]]", raw.get("rejected", []))
    return RouteDecision(
        runtime_id=str(raw["runtime_id"]),
        model=str(raw["model"]),
        model_class=str(raw["model_class"]),
        effort=str(raw["effort"]),
        effort_flag=str(raw["effort_flag"]),
        source=str(raw["source"]),
        degraded=tuple(str(item) for item in cast("list[Any]", raw.get("degraded", []))),
        rejected=tuple(
            RouteRejection(
                runtime_id=str(item["runtime_id"]),
                model=None if item.get("model") is None else str(item["model"]),
                source=str(item["source"]),
                reason=str(item["reason"]),
                detail=str(item["detail"]),
            )
            for item in rejected_raw
        ),
        catalog_digest=str(raw["catalog_digest"]),
        operation=str(raw["operation"]),
        config_mode=str(raw["config_mode"]),
        context_window_tokens=int(raw["context_window_tokens"]),
        degraded_details=tuple(str(item) for item in cast("list[Any]", raw.get("degraded_details", []))),
        requested_route=RouteKey(
            runtime_id=str(req_route["runtime_id"]),
            model_id=str(req_route["model_id"]),
            effort=str(req_route["effort"]),
        ),
        raw=raw,
    )
