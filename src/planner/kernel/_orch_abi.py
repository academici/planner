"""Shared PyO3 ABI loader and error translator for ``orch_native`` bridges.

Each calling module passes its own ``loader=import_module`` so unit tests can monkeypatch
``import_module`` on the bridge module directly without altering shared kernel state.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib import import_module
from types import ModuleType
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

__all__ = [
    "call_orch_fn",
    "error_code_from_wire",
    "load_orch_fn",
    "translate_orch_error",
]


def load_orch_fn(
    name: str,
    *,
    loader: Callable[[str], ModuleType] = import_module,
    unavailable_message: str | None = None,
    extra_details: Mapping[str, Any] | None = None,
) -> Callable[..., Any]:
    """Load callable ``orch_native.<name>``, failing closed with ``CapabilityUnavailable``."""
    try:
        mod = loader("orch_native")
    except ModuleNotFoundError as exc:
        details: dict[str, Any] = {"reason": "orch_native_unavailable"}
        if extra_details is not None:
            details.update(extra_details)
        else:
            details["function"] = name
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            unavailable_message or f"orch_native (academici-orch) is required for {name}",
            details=details,
        ) from exc
    fn = getattr(mod, name, None)
    if not callable(fn):
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            f"orch_native.{name} is not callable",
            details={"reason": "orch_native_invalid", "function": name},
        )
    return cast("Callable[..., Any]", fn)


def error_code_from_wire(raw_code: object, fallback: ErrorCode) -> ErrorCode:
    """Parse an ``ErrorCode`` from a wire string, falling back cleanly if unknown."""
    if isinstance(raw_code, str):
        try:
            return ErrorCode(raw_code)
        except ValueError:
            return fallback
    return fallback


def translate_orch_error(
    exc: Exception,
    *,
    operation: str,
    fallback_message: str | None = None,
) -> PlannerError:
    """Map an ``orch_native.OrchError`` envelope into the canonical ``PlannerError`` hierarchy."""
    envelope_obj = getattr(exc, "envelope", None)
    if not isinstance(envelope_obj, Mapping):
        return InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.{operation} raised an unexpected error",
            details={"error_type": type(exc).__name__},
        )
    envelope = cast("Mapping[str, Any]", envelope_obj)
    category = str(envelope.get("category", "internal"))
    default_msg = fallback_message or f"orch {operation} error"
    message = str(envelope.get("message", str(exc))) or default_msg
    raw_details = envelope.get("details")
    details: dict[str, Any] | None = (
        dict(cast("Mapping[str, Any]", raw_details)) if isinstance(raw_details, Mapping) else None
    )
    raw_code = envelope.get("code")
    if category == "validation":
        return ValidationFailed(
            error_code_from_wire(raw_code, ErrorCode.SCHEMA_INVALID), message, details=details
        )
    if category == "conflict":
        return Conflict(error_code_from_wire(raw_code, ErrorCode.VERSION_CONFLICT), message, details=details)
    if category == "precondition":
        return PreconditionFailed(
            error_code_from_wire(raw_code, ErrorCode.INVALID_TRANSITION), message, details=details
        )
    if category == "forbidden":
        return Forbidden(error_code_from_wire(raw_code, ErrorCode.FORBIDDEN), message, details=details)
    if category == "not_found":
        return NotFound(error_code_from_wire(raw_code, ErrorCode.NOT_FOUND), message, details=details)
    if category == "capability":
        return CapabilityUnavailable(
            error_code_from_wire(raw_code, ErrorCode.CAPABILITY_UNAVAILABLE), message, details=details
        )
    return InternalError(error_code_from_wire(raw_code, ErrorCode.INTERNAL_ERROR), message, details=details)


def call_orch_fn(
    name: str,
    *args: Any,
    loader: Callable[[str], ModuleType] = import_module,
    **kwargs: Any,
) -> Any:
    """Invoke ``orch_native.<name>(*args, **kwargs)`` with unified error translation."""
    fn = load_orch_fn(name, loader=loader)
    try:
        return fn(*args, **kwargs)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise translate_orch_error(exc, operation=name) from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.{name} failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
