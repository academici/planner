"""PyO3 bridge to ``orch_native.estimate_tokens`` and ``orch_native.verify_finalization``.

Zero Python fallback or duplicate verification logic: both token estimation and Phase-B
finalization verification delegate exclusively to ``orch_native`` (Rust ``orch-context``),
failing closed with ``CapabilityUnavailable`` if ``orch_native`` is unavailable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from importlib import import_module
from typing import Any, cast

from planner.kernel._orch_abi import call_orch_fn, translate_orch_error
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import InternalError

__all__ = [
    "VerifiedFinalizationResult",
    "estimate_tokens",
    "verify_finalization",
    "verify_finalization_raw",
]


@dataclass(frozen=True, slots=True)
class VerifiedFinalizationResult:
    """Verified Phase-B context manifest returned by ``orch_native.verify_finalization``."""

    manifest: dict[str, Any]
    host_rows: tuple[dict[str, Any], ...]
    finalization_digest: str


_translate_orch_error = translate_orch_error


def estimate_tokens(text: str) -> int:
    """Estimate tokens strictly via ``orch_native.estimate_tokens`` (``heuristic-v1``)."""
    return int(call_orch_fn("estimate_tokens", text, loader=import_module))


def verify_finalization_raw(request: Mapping[str, Any]) -> dict[str, Any]:
    """Call ``orch_native.verify_finalization`` directly and translate native errors."""
    result = call_orch_fn("verify_finalization", request, loader=import_module)
    if not isinstance(result, Mapping):
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.verify_finalization returned a non-mapping result",
        )
    return dict(cast("Mapping[str, Any]", result))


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
