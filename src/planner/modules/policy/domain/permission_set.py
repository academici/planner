"""Permission sets and narrowing delegated to ``orch-policy`` via PyO3.

``narrow(a, layer)`` and ``narrow_all(base, layers)`` invoke ``orch_native.evaluate_host_policy`` with
``kind="narrow"`` so narrowing semantics have a single authoritative implementation in Rust ``orch-policy``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .commands import CommandMode, CommandPolicy, CommandsLayer
from .network import NetworkLayer, NetworkMode, NetworkPolicy, flatten_hosts
from .operations import OperationName, OperationRule, Requirement
from .paths import PathPolicy, PathRule
from .tool_intent import EffectKind

__all__ = [
    "PermissionLayer",
    "PermissionSet",
    "canonical_document",
    "narrow",
    "narrow_all",
    "tool_allowed",
]


@dataclass(frozen=True, slots=True)
class PermissionSet:
    fs_read: tuple[PathPolicy, ...]  # conjunction: allowed when every policy allows
    fs_write: tuple[PathPolicy, ...]
    commands: CommandPolicy
    network: NetworkPolicy
    tools: tuple[frozenset[str], ...]  # conjunction of tool lists
    operations: Mapping[OperationName, OperationRule]  # always all 14 keys
    external_effects: frozenset[EffectKind]
    effects_need_approval: frozenset[EffectKind]
    allowed_isolation: frozenset[str]
    sources: tuple[str, ...]

    def __post_init__(self) -> None:
        missing = set(OperationName) - set(self.operations)
        if missing:
            raise ValueError(f"permission set misses operations {sorted(missing)}")
        object.__setattr__(self, "operations", MappingProxyType(dict(self.operations)))


@dataclass(frozen=True, slots=True)
class PermissionLayer:
    """Profile-shaped narrowing layer; ``None`` fields do not narrow."""

    source: str
    fs_read: PathPolicy | None = None
    fs_write: PathPolicy | None = None
    commands: CommandsLayer | None = None
    network: NetworkLayer | None = None
    tools: frozenset[str] | None = None
    operations: Mapping[OperationName, OperationRule] | None = None
    external_effects: frozenset[EffectKind] | None = None
    effects_need_approval: frozenset[EffectKind] | None = None
    allowed_isolation: frozenset[str] | None = None


def narrow(a: PermissionSet, layer: PermissionLayer) -> PermissionSet:
    """Narrow ``a`` by ``layer`` via ``orch_native.evaluate_host_policy`` (``kind="narrow"``)."""
    from .orch_bridge import narrow_via_orch

    return narrow_via_orch(a, layer)


def narrow_all(base: PermissionSet, layers: tuple[PermissionLayer | None, ...]) -> PermissionSet:
    """Narrow ``base`` by all non-``None`` layers in order via ``orch_native.evaluate_host_policy``."""
    active = tuple(layer for layer in layers if layer is not None)
    if not active:
        return base
    from .orch_bridge import narrow_via_orch

    return narrow_via_orch(base, *active)


def tool_allowed(tools: tuple[frozenset[str], ...], tool: str) -> bool:
    """Every list allows the tool; wildcards exist only for MCP (``mcp:*``, ``mcp:<server>/*``)."""
    return all(any(_tool_matches(pattern, tool) for pattern in allowed) for allowed in tools)


def _tool_matches(pattern: str, tool: str) -> bool:
    if pattern == tool:
        return True
    if pattern == "mcp:*":
        return tool.startswith("mcp:")
    if pattern.startswith("mcp:") and pattern.endswith("/*"):
        return tool.startswith(pattern[:-1])
    return False


def _rule_doc(rule: PathRule) -> dict[str, object]:
    doc: dict[str, object] = {"scope": rule.scope.value, "pattern": rule.pattern}
    if rule.mount is not None:
        doc["mount"] = rule.mount
    return doc


def _policy_doc(policy: PathPolicy) -> dict[str, object]:
    return {
        "allow": [_rule_doc(rule) for rule in policy.allow],
        "deny": [_rule_doc(rule) for rule in policy.deny],
    }


def _canonical_operation_rule(rule: OperationRule) -> dict[str, object]:
    """Canonical operation rule normalizing fields strictly dominated by ``deny`` or ``ask``."""
    risk = None if rule.risk is None else rule.risk.value
    if rule.deny:
        return {"deny": True, "requires": [], "capabilities": [], "warn": False, "risk": risk}
    warn = False if (rule.requires == frozenset({Requirement.ASK}) and not rule.capabilities) else rule.warn
    return {
        "deny": False,
        "requires": sorted(item.value for item in rule.requires),
        "capabilities": sorted(item.value for item in rule.capabilities),
        "warn": warn,
        "risk": risk,
    }


def canonical_document(perms: PermissionSet) -> dict[str, object]:
    """The permission set without ``sources``, sets sorted: input of ``permissions_digest``."""
    commands = perms.commands
    network_hosts = (
        sorted(flatten_hosts(perms.network.hosts)) if perms.network.mode is NetworkMode.ALLOWLIST else []
    )
    return {
        "fs_read": [_policy_doc(policy) for policy in perms.fs_read],
        "fs_write": [_policy_doc(policy) for policy in perms.fs_write],
        "commands": {
            "mode": commands.mode.value,
            "allow": [
                {
                    "program": rule.program,
                    "subcommands": None if rule.subcommands is None else sorted(rule.subcommands),
                }
                for rule in sorted(commands.allow, key=lambda item: item.program)
            ]
            if commands.mode is CommandMode.ALLOWLIST
            else [],
            "deny_patterns": list(commands.deny_patterns),
            "ask_patterns": list(commands.ask_patterns),
            "inline_interpreters": sorted(commands.inline_interpreters),
            "trust_inline_interpreters": commands.trust_inline_interpreters,
        },
        "network": {"mode": perms.network.mode.value, "hosts": network_hosts},
        "tools": [sorted(tools) for tools in perms.tools],
        "operations": {
            name.value: _canonical_operation_rule(rule) for name, rule in sorted(perms.operations.items())
        },
        "external_effects": sorted(item.value for item in perms.external_effects),
        "effects_need_approval": sorted(item.value for item in perms.effects_need_approval),
        "allowed_isolation": sorted(perms.allowed_isolation),
    }
