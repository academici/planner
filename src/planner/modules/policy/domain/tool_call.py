"""Tool call decisions and ``check_tool_call`` delegated to ``orch-policy`` via PyO3.

No shell scanning, git guard, rm guard, command allowlist, or path classifier is duplicated in Python:
``check_tool_call`` delegates directly to ``orch_native.evaluate_host_policy``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from .calls import ToolCall
from .commands import CommandPolicy
from .operations import PathFacts, TaskAuthority
from .paths import ScopeRoots
from .permission_set import PermissionSet
from .tool_intent import EnforcementMode

__all__ = [
    "DECISION_CODES",
    "Allow",
    "Ask",
    "DecisionOutcome",
    "Deny",
    "EnforcementMode",
    "ToolDecision",
    "check_tool_call",
]

DECISION_CODES = frozenset(
    {
        "tool_not_allowed",
        "path_protected",
        "path_outside_scope",
        "path_denied",
        "commands_disabled",
        "command_denied",
        "rm_outside_write_scope",
        "operation_denied",
        "requires_intent",
        "requires_task_authority",
        "capability_not_granted",
        "network_denied",
        "approval_unavailable_unattended",
    }
)


class DecisionOutcome(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"
    WARN = "warn"


@dataclass(frozen=True, slots=True)
class Allow:
    warnings: tuple[str, ...] = ()
    allowlisted: bool = False


@dataclass(frozen=True, slots=True)
class Ask:
    rule: str
    reason: str


@dataclass(frozen=True, slots=True)
class Deny:
    code: str
    rule: str
    reason: str


type ToolDecision = Allow | Ask | Deny


def check_tool_call(
    perms: PermissionSet,
    call: ToolCall,
    *,
    roots: ScopeRoots,
    facts: PathFacts,
    authority: TaskAuthority,
    mode: EnforcementMode,
    reference: CommandPolicy | None = None,
    protected_path: Callable[[str], bool] | None = None,
) -> ToolDecision:
    """Evaluate ``call`` via ``orch_native.evaluate_host_policy`` (PyO3 -> Rust ``orch-policy``)."""
    from .orch_bridge import evaluate_tool_call

    return evaluate_tool_call(
        perms,
        call,
        roots=roots,
        facts=facts,
        authority=authority,
        mode=mode,
        reference=reference,
        protected_path=protected_path,
    )
