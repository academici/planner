"""PyO3 bridge to ``orch_native.evaluate_host_policy`` (Rust ``orch-policy``).

This module is the single bridge between planner's policy domain models and the pure synchronous Rust
evaluator in ``orch-policy`` (via ``academici-orch`` / ``orch_native``). It fails closed with
``CapabilityUnavailable`` if ``orch_native`` is not installed; there is no duplicate Python parser fallback.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Mapping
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

from .calls import (
    FileDelete,
    FileEdit,
    FileRead,
    FileWrite,
    RunCommand,
    ToolCall,
    WebAccess,
)
from .commands import CommandMode, CommandPolicy, CommandRule, CommandsLayer
from .network import NetworkMode, NetworkPolicy
from .operations import (
    AccessCapability,
    OperationName,
    OperationRule,
    PathFacts,
    Requirement,
    StaticPathFacts,
    TaskAuthority,
)
from .paths import PathPolicy, PathRule, PathScope, ScopeRoots
from .permission_set import PermissionLayer, PermissionSet
from .profiles import validate_command_regex
from .tool_call import Allow, Ask, Deny, ToolDecision
from .tool_intent import EffectKind, EnforcementMode, RiskClass

__all__ = [
    "evaluate_hook_via_orch",
    "evaluate_host_policy_raw",
    "evaluate_tool_call",
    "narrow_via_orch",
    "permission_layer_to_orch_wire",
    "permission_set_from_orch_wire",
    "permission_set_to_orch_wire",
]

type _EvalFn = Callable[[Mapping[str, Any]], dict[str, Any]]


def _load_evaluator() -> _EvalFn:
    """Resolve ``orch_native.evaluate_host_policy``; fail closed when unavailable."""
    try:
        mod = import_module("orch_native")
    except ModuleNotFoundError as exc:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "orch_native (academici-orch) is required for host policy evaluation",
            details={"reason": "orch_native_unavailable"},
        ) from exc
    fn = getattr(mod, "evaluate_host_policy", None)
    if not callable(fn):
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "orch_native.evaluate_host_policy is not callable",
            details={"reason": "orch_native_invalid"},
        )
    return cast("_EvalFn", fn)


def _error_code_from_wire(raw_code: object, fallback: ErrorCode) -> ErrorCode:
    if isinstance(raw_code, str):
        try:
            return ErrorCode(raw_code)
        except ValueError:
            return fallback
    return fallback


def _translate_orch_error(exc: Exception) -> PlannerError:
    """Map an ``orch_native.OrchError`` carrying a v1 ``ErrorEnvelope`` to a ``PlannerError``."""
    envelope_obj = getattr(exc, "envelope", None)
    if not isinstance(envelope_obj, Mapping):
        return InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.evaluate_host_policy raised an unexpected error",
            details={"error_type": type(exc).__name__},
        )
    envelope = cast("Mapping[str, Any]", envelope_obj)
    category = str(envelope.get("category", "internal"))
    message = str(envelope.get("message", str(exc))) or "orch host policy error"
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


def evaluate_host_policy_raw(request: Mapping[str, Any]) -> dict[str, Any]:
    """Call ``orch_native.evaluate_host_policy`` directly and translate native errors."""
    evaluator = _load_evaluator()
    try:
        result = evaluator(request)
    except PlannerError:
        raise
    except Exception as exc:
        if hasattr(exc, "envelope"):
            raise _translate_orch_error(exc) from exc
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            f"orch_native.evaluate_host_policy failed: {type(exc).__name__}",
            details={"error_type": type(exc).__name__},
        ) from exc
    if not isinstance(result, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "orch_native.evaluate_host_policy returned a non-mapping result",
        )
    return dict(result)


# ---------------------------------------------------------------------------
# Wire serializers (planner domain -> orch-policy serde JSON)
# ---------------------------------------------------------------------------


def _path_rule_to_wire(rule: PathRule) -> dict[str, Any]:
    doc: dict[str, Any] = {"scope": rule.scope.value, "pattern": rule.pattern}
    if rule.mount is not None:
        doc["mount"] = rule.mount
    return doc


def _path_policy_to_wire(policy: PathPolicy) -> dict[str, Any]:
    return {
        "allow": [_path_rule_to_wire(rule) for rule in policy.allow],
        "deny": [_path_rule_to_wire(rule) for rule in policy.deny],
    }


def _command_rule_to_wire(rule: CommandRule) -> dict[str, Any]:
    return {
        "program": rule.program,
        "subcommands": None if rule.subcommands is None else sorted(rule.subcommands),
    }


def _validate_patterns(patterns: tuple[str, ...], pointer: str) -> list[str]:
    for index, pattern in enumerate(patterns):
        validate_command_regex(pattern, f"{pointer}/{index}", index=index)
    return list(patterns)


def _command_policy_to_wire(policy: CommandPolicy) -> dict[str, Any]:
    return {
        "mode": policy.mode.value,
        "allow": [_command_rule_to_wire(rule) for rule in policy.allow],
        "deny_patterns": _validate_patterns(policy.deny_patterns, "/commands/deny_patterns"),
        "ask_patterns": _validate_patterns(policy.ask_patterns, "/commands/ask_patterns"),
        "inline_interpreters": sorted(policy.inline_interpreters),
        "trust_inline_interpreters": policy.trust_inline_interpreters,
    }


def _commands_layer_to_wire(layer: CommandsLayer) -> dict[str, Any]:
    return {
        "mode": None if layer.mode is None else layer.mode.value,
        "allow": None if layer.allow is None else [_command_rule_to_wire(rule) for rule in layer.allow],
        "deny_patterns": _validate_patterns(layer.deny_patterns, "/commands/deny_patterns"),
        "ask_patterns": _validate_patterns(layer.ask_patterns, "/commands/ask_patterns"),
        "inline_interpreters": sorted(layer.inline_interpreters),
        "trust_inline_interpreters": layer.trust_inline_interpreters,
    }


def _operation_rule_to_wire(rule: OperationRule) -> dict[str, Any]:
    return {
        "deny": rule.deny,
        "requires": sorted(item.value for item in rule.requires),
        "capabilities": sorted(item.value for item in rule.capabilities),
        "warn": rule.warn,
        "risk": None if rule.risk is None else rule.risk.value,
    }


def permission_set_to_orch_wire(perms: PermissionSet) -> dict[str, Any]:
    """Serialize a ``PermissionSet`` to the exact serde JSON layout of ``orch_policy::PermissionSet``."""
    return {
        "fs_read": [_path_policy_to_wire(policy) for policy in perms.fs_read],
        "fs_write": [_path_policy_to_wire(policy) for policy in perms.fs_write],
        "commands": _command_policy_to_wire(perms.commands),
        "network": {
            "mode": perms.network.mode.value,
            "hosts": [sorted(group) for group in perms.network.hosts],
        },
        "tools": [sorted(group) for group in perms.tools],
        "operations": {
            name.value: _operation_rule_to_wire(rule) for name, rule in sorted(perms.operations.items())
        },
        "external_effects": sorted(item.value for item in perms.external_effects),
        "effects_need_approval": sorted(item.value for item in perms.effects_need_approval),
        "allowed_isolation": sorted(perms.allowed_isolation),
        "sources": list(perms.sources),
    }


def permission_layer_to_orch_wire(layer: PermissionLayer) -> dict[str, Any]:
    """Serialize a ``PermissionLayer`` to ``orch_policy::PermissionLayer`` serde JSON."""
    network_mode = None if layer.network is None or layer.network.mode is None else layer.network.mode.value
    network_hosts = (
        None if layer.network is None or layer.network.hosts is None else sorted(layer.network.hosts)
    )
    return {
        "source": layer.source,
        "fs_read": None if layer.fs_read is None else _path_policy_to_wire(layer.fs_read),
        "fs_write": None if layer.fs_write is None else _path_policy_to_wire(layer.fs_write),
        "commands": None if layer.commands is None else _commands_layer_to_wire(layer.commands),
        "network_mode": network_mode,
        "network_hosts": network_hosts,
        "tools": None if layer.tools is None else sorted(layer.tools),
        "operations": (
            None
            if layer.operations is None
            else {name.value: _operation_rule_to_wire(rule) for name, rule in layer.operations.items()}
        ),
        "external_effects": (
            None if layer.external_effects is None else sorted(item.value for item in layer.external_effects)
        ),
        "effects_need_approval": (
            None
            if layer.effects_need_approval is None
            else sorted(item.value for item in layer.effects_need_approval)
        ),
        "allowed_isolation": None if layer.allowed_isolation is None else sorted(layer.allowed_isolation),
    }


def _tool_call_to_wire(call: ToolCall) -> dict[str, Any]:
    if isinstance(call, FileRead):
        return {"call_type": "file_read", "path": call.path}
    if isinstance(call, FileWrite):
        return {"call_type": "file_write", "path": call.path}
    if isinstance(call, FileEdit):
        return {"call_type": "file_edit", "path": call.path}
    if isinstance(call, FileDelete):
        return {"call_type": "file_delete", "path": call.path}
    if isinstance(call, RunCommand):
        return {"call_type": "run_command", "command": call.command, "cwd": call.cwd}
    if isinstance(call, WebAccess):
        return {"call_type": "web_access", "tool": call.tool, "url": call.url, "query": call.query}
    return {"call_type": "mcp_call", "server": call.server, "tool": call.tool}


def _scope_roots_to_wire(roots: ScopeRoots) -> dict[str, Any]:
    return {
        "worktrees": dict(roots.worktrees),
        "materials": roots.materials,
        "tmp": roots.tmp,
        "home": roots.home,
        "safe_dirs": list(roots.safe_dirs),
        "protected": list(roots.protected),
        "remote_hosts": sorted(roots.remote_hosts),
        "git_read_target": None if roots.git_read_target is None else list(roots.git_read_target),
        "shared_tmp": roots.shared_tmp,
        "system_libraries": list(roots.system_libraries),
        "system_directory_entries": list(roots.system_directory_entries),
        "git_rm": roots.git_rm,
        "git_worktree_destination": roots.git_worktree_destination,
        "project_full_files": roots.project_full_files,
    }


def _task_authority_to_wire(authority: TaskAuthority) -> dict[str, Any]:
    return {
        "write_scope": (
            None
            if authority.write_scope is None
            else [_path_rule_to_wire(rule) for rule in authority.write_scope]
        ),
        "delete_scope": [_path_rule_to_wire(rule) for rule in authority.delete_scope],
        "operations": sorted(op.value for op in authority.operations),
        "capabilities": sorted(cap.value for cap in authority.capabilities),
    }


def _base_cwd(roots: ScopeRoots) -> str:
    if len(roots.worktrees) == 1:
        return next(iter(roots.worktrees.values()))
    return "/"


def _snapshot_to_wire(snap: StaticPathFacts, *, roots: ScopeRoots) -> dict[str, Any]:
    return {
        "origins_by_path": {
            path: sorted(origin.value for origin in origins) for path, origins in snap.origins_by_path.items()
        },
        "links": dict(snap.links),
        "home": snap.home if snap.home is not None else roots.home,
        "max_glob_matches": snap.max_glob_matches,
        "verified_null_device": snap.verified_null_device,
    }


def _path_facts_to_wire(facts: PathFacts, *, call: ToolCall, roots: ScopeRoots) -> dict[str, Any]:
    if isinstance(facts, StaticPathFacts):
        return _snapshot_to_wire(facts, roots=roots)
    snapshot_fn = getattr(facts, "snapshot", None)
    if callable(snapshot_fn):
        snap = snapshot_fn()
        if not isinstance(snap, StaticPathFacts):
            raise CapabilityUnavailable(
                ErrorCode.CAPABILITY_UNAVAILABLE,
                "PathFacts.snapshot() must return a StaticPathFacts snapshot",
                details={"reason": "invalid_path_facts_snapshot", "call_type": type(call).__name__},
            )
        return _snapshot_to_wire(snap, roots=roots)
    if isinstance(call, RunCommand):
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "RunCommand host policy evaluation requires StaticPathFacts or a PathFacts provider "
            "implementing snapshot()",
            details={"reason": "path_facts_snapshot_unavailable", "call_type": "run_command"},
        )
    origins_by_path: dict[str, list[str]] = {}
    links: dict[str, str] = {}
    base = _base_cwd(roots)
    if isinstance(call, FileRead | FileWrite | FileEdit | FileDelete):
        expanded = call.path
        if roots.home is not None and (call.path == "~" or call.path.startswith("~/")):
            expanded = roots.home + call.path[1:]
        joined = posixpath.normpath(posixpath.join(base, expanded))
        raw_joined = posixpath.normpath(posixpath.join(base, call.path))
        resolved = facts.resolve(call.path, base)
        if resolved != joined:
            links[joined] = resolved
        if resolved != raw_joined:
            links[raw_joined] = resolved
        if resolved != call.path:
            links[call.path] = resolved
        origins_by_path[resolved] = sorted(origin.value for origin in facts.origins(resolved))
        if isinstance(call, FileDelete):
            for entry in facts.deletion_entries(resolved):
                resolved_entry = facts.resolve(entry, base)
                if resolved_entry != entry:
                    links[entry] = resolved_entry
                origins_by_path[resolved_entry] = sorted(
                    origin.value for origin in facts.origins(resolved_entry)
                )
    return {
        "origins_by_path": origins_by_path,
        "links": links,
        "home": roots.home,
        "max_glob_matches": 1000,
        "verified_null_device": facts.is_null_device("/dev/null"),
    }


# ---------------------------------------------------------------------------
# Wire deserializers (orch-policy serde JSON -> planner domain)
# ---------------------------------------------------------------------------


def _path_rule_from_wire(doc: Mapping[str, Any]) -> PathRule:
    mount_raw = doc.get("mount")
    return PathRule(
        scope=PathScope(str(doc["scope"])),
        pattern=str(doc["pattern"]),
        mount=None if mount_raw is None else str(mount_raw),
    )


def _path_policy_from_wire(doc: Mapping[str, Any]) -> PathPolicy:
    return PathPolicy(
        allow=tuple(_path_rule_from_wire(item) for item in cast("list[Mapping[str, Any]]", doc["allow"])),
        deny=tuple(_path_rule_from_wire(item) for item in cast("list[Mapping[str, Any]]", doc["deny"])),
    )


def _command_rule_from_wire(doc: Mapping[str, Any]) -> CommandRule:
    subs_raw = doc.get("subcommands")
    return CommandRule(
        program=str(doc["program"]),
        subcommands=None if subs_raw is None else frozenset(str(s) for s in cast("list[Any]", subs_raw)),
    )


def _command_policy_from_wire(doc: Mapping[str, Any]) -> CommandPolicy:
    return CommandPolicy(
        mode=CommandMode(str(doc["mode"])),
        allow=tuple(_command_rule_from_wire(item) for item in cast("list[Mapping[str, Any]]", doc["allow"])),
        deny_patterns=tuple(str(p) for p in cast("list[Any]", doc["deny_patterns"])),
        ask_patterns=tuple(str(p) for p in cast("list[Any]", doc["ask_patterns"])),
        inline_interpreters=frozenset(str(p) for p in cast("list[Any]", doc["inline_interpreters"])),
        trust_inline_interpreters=bool(doc["trust_inline_interpreters"]),
    )


def _operation_rule_from_wire(doc: Mapping[str, Any]) -> OperationRule:
    risk_raw = doc.get("risk")
    return OperationRule(
        deny=bool(doc["deny"]),
        requires=frozenset(Requirement(str(r)) for r in cast("list[Any]", doc["requires"])),
        capabilities=frozenset(AccessCapability(str(c)) for c in cast("list[Any]", doc["capabilities"])),
        warn=bool(doc["warn"]),
        risk=None if risk_raw is None else RiskClass(str(risk_raw)),
    )


def permission_set_from_orch_wire(doc: Mapping[str, Any]) -> PermissionSet:
    """Deserialize an ``orch_policy::PermissionSet`` dict returned by ``orch_native``."""
    net_doc = cast("Mapping[str, Any]", doc["network"])
    ops_doc = cast("Mapping[str, Mapping[str, Any]]", doc["operations"])
    return PermissionSet(
        fs_read=tuple(
            _path_policy_from_wire(item) for item in cast("list[Mapping[str, Any]]", doc["fs_read"])
        ),
        fs_write=tuple(
            _path_policy_from_wire(item) for item in cast("list[Mapping[str, Any]]", doc["fs_write"])
        ),
        commands=_command_policy_from_wire(cast("Mapping[str, Any]", doc["commands"])),
        network=NetworkPolicy(
            mode=NetworkMode(str(net_doc["mode"])),
            hosts=tuple(
                frozenset(str(host) for host in group) for group in cast("list[list[Any]]", net_doc["hosts"])
            ),
        ),
        tools=tuple(frozenset(str(t) for t in group) for group in cast("list[list[Any]]", doc["tools"])),
        operations={OperationName(name): _operation_rule_from_wire(rule) for name, rule in ops_doc.items()},
        external_effects=frozenset(
            EffectKind(str(item)) for item in cast("list[Any]", doc["external_effects"])
        ),
        effects_need_approval=frozenset(
            EffectKind(str(item)) for item in cast("list[Any]", doc["effects_need_approval"])
        ),
        allowed_isolation=frozenset(str(item) for item in cast("list[Any]", doc["allowed_isolation"])),
        sources=tuple(str(item) for item in cast("list[Any]", doc["sources"])),
    )


def _tool_decision_from_wire(doc: Mapping[str, Any]) -> ToolDecision:
    kind = str(doc.get("decision", ""))
    if kind == "allow":
        warnings = tuple(str(item) for item in cast("list[Any]", doc.get("warnings", [])))
        return Allow(warnings=warnings, allowlisted=bool(doc.get("allowlisted", False)))
    if kind == "ask":
        return Ask(rule=str(doc["rule"]), reason=str(doc["reason"]))
    if kind == "deny":
        return Deny(code=str(doc["code"]), rule=str(doc["rule"]), reason=str(doc["reason"]))
    raise InternalError(
        ErrorCode.INTERNAL_ERROR,
        f"unexpected ToolDecision variant from orch_native: {kind!r}",
    )


# ---------------------------------------------------------------------------
# High-level bridge entry points
# ---------------------------------------------------------------------------


def narrow_via_orch(perms: PermissionSet, *layers: PermissionLayer) -> PermissionSet:
    """Apply one or more ``PermissionLayer`` narrowings via ``orch_native.evaluate_host_policy``."""
    payload: dict[str, Any] = {
        "kind": "narrow",
        "permissions": permission_set_to_orch_wire(perms),
        "narrow_layers": [permission_layer_to_orch_wire(layer) for layer in layers],
    }
    raw = evaluate_host_policy_raw(payload)
    return permission_set_from_orch_wire(raw)


def evaluate_tool_call(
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
    """Evaluate a tool call via ``orch_native.evaluate_host_policy`` (``kind="tool_call"``)."""
    payload: dict[str, Any] = {
        "kind": "tool_call",
        "permissions": permission_set_to_orch_wire(perms),
        "call": _tool_call_to_wire(call),
        "roots": _scope_roots_to_wire(roots),
        "path_facts": _path_facts_to_wire(facts, call=call, roots=roots),
        "authority": _task_authority_to_wire(authority),
        "mode": EnforcementMode(mode).value,
    }
    if reference is not None:
        payload["reference"] = _command_policy_to_wire(reference)
    decision = _tool_decision_from_wire(evaluate_host_policy_raw(payload))
    if (
        not isinstance(decision, Deny)
        and protected_path is not None
        and isinstance(call, FileRead | FileWrite | FileEdit | FileDelete)
    ):
        resolved = facts.resolve(call.path, _base_cwd(roots))
        if protected_path(resolved):
            return Deny("path_protected", resolved, "path is reserved by the checkout hook")
        if isinstance(call, FileDelete):
            for entry in facts.deletion_entries(resolved):
                if protected_path(entry):
                    return Deny("path_protected", entry, "path is reserved by the checkout hook")
    return decision


def evaluate_hook_via_orch(
    event: Mapping[str, Any],
    *,
    surface: str,
    mode: str,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a hook decision via ``orch_native.evaluate_host_policy`` (``kind="hook"``)."""
    payload: dict[str, Any] = {
        "kind": "hook",
        "event": dict(event),
        "surface": surface,
        "mode": mode,
    }
    if context is not None:
        payload["context"] = dict(context)
    return evaluate_host_policy_raw(payload)
