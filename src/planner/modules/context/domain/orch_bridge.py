"""PyO3 bridge to ``orch_native.estimate_tokens`` and ``orch_native.verify_finalization``.

Zero Python fallback or duplicate verification logic: both token estimation and Phase-B
finalization verification delegate exclusively to ``orch_native`` (Rust ``orch-context``),
failing closed with ``CapabilityUnavailable`` if ``orch_native`` is unavailable.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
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

__all__ = [
    "VerifiedFinalizationResult",
    "estimate_tokens",
    "verify_finalization",
    "verify_finalization_raw",
]

type _EstimateFn = Callable[[str], int]
type _VerifyFn = Callable[[Mapping[str, Any]], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class VerifiedFinalizationResult:
    """Verified Phase-B context manifest returned by ``orch_native.verify_finalization``."""

    manifest: dict[str, Any]
    host_rows: tuple[dict[str, Any], ...]
    finalization_digest: str


def _load_fn(name: str) -> Callable[..., Any]:
    try:
        mod = import_module("orch_native")
    except ModuleNotFoundError as exc:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            f"orch_native (academici-orch) is required for {name}",
            details={"reason": "orch_native_unavailable", "function": name},
        ) from exc
    fn = getattr(mod, name, None)
    if not callable(fn):
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            f"orch_native.{name} is not callable",
            details={"reason": "orch_native_invalid", "function": name},
        )
    return cast("Callable[..., Any]", fn)


def _error_code_from_wire(raw_code: object, fallback: ErrorCode) -> ErrorCode:
    if isinstance(raw_code, str):
        try:
            return ErrorCode(raw_code)
        except ValueError:
            return fallback
    return fallback


def _translate_orch_error(exc: Exception, *, operation: str) -> PlannerError:
    envelope_obj = getattr(exc, "envelope", None)
    if not isinstance(envelope_obj, Mapping):
        return InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.{operation} raised an unexpected error",
            details={"error_type": type(exc).__name__},
        )
    envelope = cast("Mapping[str, Any]", envelope_obj)
    category = str(envelope.get("category", "internal"))
    message = str(envelope.get("message", str(exc))) or f"orch {operation} error"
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


def estimate_tokens(text: str) -> int:
    """Estimate tokens strictly via ``orch_native.estimate_tokens`` (``heuristic-v1``)."""
    fn = cast("_EstimateFn", _load_fn("estimate_tokens"))
    try:
        return int(fn(text))
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc, operation="estimate_tokens") from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.estimate_tokens failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc


def verify_finalization_raw(request: Mapping[str, Any]) -> dict[str, Any]:
    """Call ``orch_native.verify_finalization`` directly and translate native errors."""
    fn = cast("_VerifyFn", _load_fn("verify_finalization"))
    try:
        result = fn(request)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc, operation="verify_finalization") from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.verify_finalization failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
    if not isinstance(result, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.verify_finalization returned a non-mapping result",
        )
    return dict(result)


def verify_finalization(request: Mapping[str, Any]) -> VerifiedFinalizationResult:
    """Verify a Phase-B finalization payload exclusively through ``orch_native.verify_finalization``."""
    raw = verify_finalization_raw(request)
    manifest = dict(cast("Mapping[str, Any]", raw["manifest"]))
    host_rows_raw = cast("list[Mapping[str, Any]]", raw.get("host_rows", []))
    return VerifiedFinalizationResult(
        manifest=manifest,
        host_rows=tuple(dict(row) for row in host_rows_raw),
        finalization_digest=str(raw["finalization_digest"]),
    )
