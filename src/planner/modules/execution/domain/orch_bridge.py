"""PyO3 bridge to ``orch_native.select_ready_tasks`` and ``orch_native.decide_advance``.

Zero Python scheduling or workflow transition duplication: every scheduling decision and
task-advance decision delegates exclusively to ``orch_native`` (Rust ``orch-engine``),
failing closed with ``CapabilityUnavailable`` if ``orch_native`` is unavailable.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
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

__all__ = [
    "AdvanceDecision",
    "CauseRef",
    "decide_advance",
    "decide_advance_action",
    "select_ready_tasks",
]

type _SelectReadyFn = Callable[[Mapping[str, Any], int | None], list[str]]
type _DecideAdvanceFn = Callable[..., Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class CauseRef:
    kind: str
    id: str


@dataclass(frozen=True, slots=True)
class AdvanceDecision:
    """Versioned ``ai-core`` v1 advance decision returned by ``orch_native.decide_advance``."""

    schema_version: str
    task_key: str
    expected_state_version: int
    action: str
    advance_rule: str
    stage_id: str | None
    round_no: int | None
    reason_codes: tuple[str, ...]
    blocking_code: str | None
    cause_refs: tuple[CauseRef, ...]
    decided_at: str
    raw: Mapping[str, Any] = field(default_factory=dict[str, Any])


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


def select_ready_tasks(inputs: Mapping[str, Any], *, limit: int | None = None) -> tuple[str, ...]:
    """Select assignable task IDs exclusively through ``orch_native.select_ready_tasks``."""
    fn = cast("_SelectReadyFn", _load_fn("select_ready_tasks"))
    try:
        chosen = fn(inputs, limit)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc, operation="select_ready_tasks") from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.select_ready_tasks failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
    return tuple(str(item) for item in chosen)


def decide_advance_action(
    *,
    state: Mapping[str, Any],
    workflow: Mapping[str, Any],
    policy: Mapping[str, Any],
    now: str,
) -> dict[str, Any]:
    """Compute raw ``ActionDecision`` exclusively through ``orch_native.decide_advance``."""
    fn = cast("_DecideAdvanceFn", _load_fn("decide_advance"))
    try:
        result = fn(state, workflow, policy, now)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc, operation="decide_advance") from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.decide_advance failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
    if not isinstance(result, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.decide_advance returned a non-mapping result",
        )
    return dict(result)


def decide_advance(
    *,
    state: Mapping[str, Any],
    workflow: Mapping[str, Any],
    policy: Mapping[str, Any],
    now: str,
    expected_state_version: int,
) -> AdvanceDecision:
    """Compute version-checked v1 ``AdvanceDecision`` exclusively through ``orch_native.decide_advance``."""
    fn = cast("_DecideAdvanceFn", _load_fn("decide_advance"))
    try:
        raw = fn(state, workflow, policy, now, expected_state_version=expected_state_version)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc, operation="decide_advance") from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.decide_advance failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
    if not isinstance(raw, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.decide_advance returned a non-mapping result",
        )
    raw_dict = dict(raw)
    refs_raw = cast("list[Mapping[str, Any]]", raw_dict.get("cause_refs", []))
    stage_raw = raw_dict.get("stage_id")
    round_raw = raw_dict.get("round_no")
    blocking_raw = raw_dict.get("blocking_code")
    return AdvanceDecision(
        schema_version=str(raw_dict["schema_version"]),
        task_key=str(raw_dict["task_key"]),
        expected_state_version=int(raw_dict["expected_state_version"]),
        action=str(raw_dict["action"]),
        advance_rule=str(raw_dict["advance_rule"]),
        stage_id=None if stage_raw is None else str(stage_raw),
        round_no=None if round_raw is None else int(round_raw),
        reason_codes=tuple(str(item) for item in cast("list[Any]", raw_dict.get("reason_codes", []))),
        blocking_code=None if blocking_raw is None else str(blocking_raw),
        cause_refs=tuple(CauseRef(kind=str(item["kind"]), id=str(item["id"])) for item in refs_raw),
        decided_at=str(raw_dict["decided_at"]),
        raw=raw_dict,
    )
