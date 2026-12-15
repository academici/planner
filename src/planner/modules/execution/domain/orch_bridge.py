"""PyO3 bridge to ``orch_native.select_ready_tasks`` and ``orch_native.decide_advance``.

Zero Python scheduling or workflow transition duplication: every scheduling decision and
task-advance decision delegates exclusively to ``orch_native`` (Rust ``orch-engine``),
failing closed with ``CapabilityUnavailable`` if ``orch_native`` is unavailable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import InternalError
from planner.modules.runtimes.public import call_orch_fn, translate_orch_error

__all__ = [
    "AdvanceDecision",
    "CauseRef",
    "decide_advance",
    "decide_advance_action",
    "select_ready_tasks",
    "translate_orch_error",
]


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


def select_ready_tasks(inputs: Mapping[str, Any], *, limit: int | None = None) -> tuple[str, ...]:
    """Select assignable task IDs exclusively through ``orch_native.select_ready_tasks``."""
    chosen = cast("list[Any]", call_orch_fn("select_ready_tasks", inputs, limit))
    return tuple(str(item) for item in chosen)


def decide_advance_action(
    *,
    state: Mapping[str, Any],
    workflow: Mapping[str, Any],
    policy: Mapping[str, Any],
    now: str,
) -> dict[str, Any]:
    """Compute raw ``ActionDecision`` exclusively through ``orch_native.decide_advance``."""
    result = call_orch_fn("decide_advance", state, workflow, policy, now)
    if not isinstance(result, Mapping):
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.decide_advance returned a non-mapping result",
        )
    return dict(cast("Mapping[str, Any]", result))


def decide_advance(
    *,
    state: Mapping[str, Any],
    workflow: Mapping[str, Any],
    policy: Mapping[str, Any],
    now: str,
    expected_state_version: int,
) -> AdvanceDecision:
    """Compute version-checked v1 ``AdvanceDecision`` exclusively through ``orch_native.decide_advance``."""
    raw = call_orch_fn(
        "decide_advance",
        state,
        workflow,
        policy,
        now,
        expected_state_version=expected_state_version,
    )
    if not isinstance(raw, Mapping):
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.decide_advance returned a non-mapping result",
        )
    raw_dict = dict(cast("Mapping[str, Any]", raw))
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
