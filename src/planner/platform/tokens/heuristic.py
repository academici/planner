"""Thin delegation wrapper to the Rust ``orch_native.estimate_tokens`` estimator (ADR 0027)."""

from __future__ import annotations

from typing import Final, Literal

import orch_native

__all__ = [
    "ESTIMATOR_ID",
    "HeuristicTokenEstimator",
    "estimate_tokens",
]

ESTIMATOR_ID: Final[Literal["heuristic-v1"]] = "heuristic-v1"


def estimate_tokens(text: str) -> int:
    """Delegate deterministic token estimation to ``orch_native.estimate_tokens``."""
    return int(orch_native.estimate_tokens(text))


class HeuristicTokenEstimator:
    """Built-in ``TokenEstimator`` implementation ``heuristic-v1`` backed by ``orch_native``."""

    estimator_id: str = ESTIMATOR_ID

    def estimate(self, text: str) -> int:
        return estimate_tokens(text)
