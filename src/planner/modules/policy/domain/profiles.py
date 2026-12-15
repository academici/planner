"""Policy profiles and permission documents.

Documents are validated strictly here so the pure core refuses unknown fields, unknown enum values,
missing operations, and invalid regular expressions with ``SCHEMA_INVALID``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.isolation import is_builtin_isolation_profile, is_plugin_isolation_profile

from .commands import CommandMode, CommandPolicy, CommandRule, CommandsLayer
from .network import NetworkLayer, NetworkMode, NetworkPolicy
from .operations import AccessCapability, OperationDecision, OperationName, OperationRule, rule_from_decision
from .paths import PathPolicy, PathRule, PathScope, unrestricted_policy
from .permission_set import PermissionLayer, PermissionSet
from .tool_intent import EffectKind, RiskClass

__all__ = [
    "BUILTIN_PROFILE_IDS",
    "PROFILE_SCHEMA",
    "PolicyProfile",
    "parse_layer",
    "parse_profile",
    "permission_set_from_document",
    "validate_command_regex",
]

PROFILE_SCHEMA = "urn:planner:policy:profile:v1"
BUILTIN_PROFILE_IDS = ("workspace-contained", "read-only", "trusted-full-access")

_ID_RE = re.compile(r"[a-z][a-z0-9-]{1,40}")
_SEMVER_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_MOUNT_RE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_PATTERN_RE = re.compile(r"(?!/)(?!.*(^|/)\.\.(/|$))[^\x00]+", re.DOTALL)
_PROGRAM_RE = re.compile(r"[A-Za-z0-9_.+-]{1,64}")
_SUBCOMMAND_RE = re.compile(r"(\*|[a-z0-9][a-z0-9-]{0,63})(:[a-z0-9][a-z0-9-]{0,63})?")
_HOST_RE = re.compile(r"(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:[0-9]{1,5})?")
_TOOL_RE = re.compile(
    r"fs\.(read|write|edit|delete)|shell\.run|web\.(fetch|search)|mcp:\*"
    r"|mcp:[a-z0-9][a-z0-9_-]{0,63}/(\*|[A-Za-z0-9_.-]{1,128})"
)
_PROFILE_KEYS = frozenset(
    {
        "schema",
        "id",
        "version",
        "description",
        "requires_host_flag",
        "allowed_isolation",
        "fs",
        "commands",
        "network",
        "tools",
        "effects",
        "operations",
    }
)
_LAYER_KEYS = frozenset(
    {"allowed_isolation", "fs", "commands", "network", "tools", "effects", "operations", "source"}
)
_COMMAND_KEYS = (
    "mode",
    "programs",
    "subcommands",
    "deny_patterns",
    "ask_patterns",
    "inline_interpreters",
    "trust_inline_interpreters",
)
_VIEW_KEYS = frozenset(
    {
        "fs_read",
        "fs_write",
        "commands",
        "network",
        "tools",
        "operations",
        "external_effects",
        "effects_need_approval",
        "allowed_isolation",
        "sources",
        "digest",
    }
)


@dataclass(frozen=True, slots=True)
class PolicyProfile:
    id: str
    version: str
    description: str
    requires_host_flag: bool
    permissions: PermissionSet


def _fail(pointer: str, reason: str, **extra: str | int) -> NoReturn:
    raise ValidationFailed(
        ErrorCode.SCHEMA_INVALID,
        f"policy document is invalid at {pointer or '/'}: {reason}",
        details={"pointer": pointer, "reason": reason, **extra},
    )


def _object(value: object, pointer: str, keys: frozenset[str] | tuple[str, ...]) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        _fail(pointer, "expected an object")
    mapping = cast("Mapping[str, object]", value)
    unknown = sorted(set(mapping) - set(keys))
    if unknown:
        _fail(f"{pointer}/{unknown[0]}", "unknown field")
    return mapping


def _require(mapping: Mapping[str, object], pointer: str, *keys: str) -> None:
    for key in keys:
        if key not in mapping:
            _fail(f"{pointer}/{key}", "required field is missing")


def _bool(value: object, pointer: str) -> bool:
    if not isinstance(value, bool):
        _fail(pointer, "expected a boolean")
    return value


def _string(value: object, pointer: str, pattern: re.Pattern[str] | None = None, *, limit: int = 500) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        _fail(pointer, "expected a non-empty string")
    if pattern is not None and pattern.fullmatch(value) is None:
        _fail(pointer, "value does not match its pattern")
    return value


def _strings(value: object, pointer: str, pattern: re.Pattern[str] | None = None) -> tuple[str, ...]:
    if not isinstance(value, list):
        _fail(pointer, "expected an array")
    items = cast("list[object]", value)
    result = tuple(
        _string(item, f"{pointer}/{index}", pattern, limit=2000) for index, item in enumerate(items)
    )
    if len(set(result)) != len(result) and pattern is not None:
        _fail(pointer, "items must be unique")
    return result


def _enum[E: StrEnum](kind: type[E], value: object, pointer: str) -> E:
    if isinstance(value, str):
        for member in kind:
            if member.value == value:
                return member
    _fail(pointer, f"unknown {kind.__name__} value")


def _enums[E: StrEnum](kind: type[E], value: object, pointer: str) -> frozenset[E]:
    items = _strings(value, pointer)
    if len(set(items)) != len(items):
        _fail(pointer, "items must be unique")
    return frozenset(_enum(kind, item, f"{pointer}/{index}") for index, item in enumerate(items))


_RUST_INLINE_FLAGS = frozenset("imsux-")
_MAX_QUANTIFIER_BOUND = 10_000


def _parse_quantifier_brace(pattern: str, start: int) -> tuple[int, str | None]:
    """Validate ``{m}``, ``{m,}``, or ``{m,n}`` accepted by both Python ``re`` and Rust ``regex``."""
    n = len(pattern)
    idx = start + 1
    m_start = idx
    while idx < n and pattern[idx].isdigit():
        idx += 1
    if idx == m_start or idx >= n:
        return start + 1, "unescaped '{' is not a Rust-regex counted repetition ({m}, {m,}, or {m,n})"
    low = int(pattern[m_start:idx])
    if low > _MAX_QUANTIFIER_BOUND:
        return idx, f"repetition bound exceeds {_MAX_QUANTIFIER_BOUND}"
    if pattern[idx] == "}":
        return idx + 1, None
    if pattern[idx] != ",":
        return start + 1, "unescaped '{' is not a Rust-regex counted repetition ({m}, {m,}, or {m,n})"
    idx += 1
    if idx < n and pattern[idx] == "}":
        return idx + 1, None
    h_start = idx
    while idx < n and pattern[idx].isdigit():
        idx += 1
    if idx == h_start or idx >= n or pattern[idx] != "}":
        return start + 1, "unescaped '{' is not a Rust-regex counted repetition ({m}, {m,}, or {m,n})"
    high = int(pattern[h_start:idx])
    if high > _MAX_QUANTIFIER_BOUND or high < low:
        return idx, f"invalid repetition range {{{low},{high}}}"
    return idx + 1, None


_CLASS_OPS = frozenset({"--", "&&", "~~", "||"})
_FORBIDDEN_CLASS_ESCAPES = {
    "b": r"[\b] inside a character class is not supported by Rust regex",
    "N": r"\N{...} named escapes are not supported by Rust regex",
    "Z": r"\Z is not supported by Rust regex",
}
_FORBIDDEN_ESCAPES = {
    "N": r"\N{...} named escapes are not supported by Rust regex",
    "Z": r"\Z is not supported by Rust regex",
}
_FORBIDDEN_GROUP_EXT = {
    "=": "lookahead assertions are not supported by Rust regex",
    "!": "lookahead assertions are not supported by Rust regex",
    ">": "atomic groups (?>...) are not supported by Rust regex",
    "(": "conditional expressions (?(...)...) are not supported by Rust regex",
    "#": "inline comments (?#...) are not supported by Rust regex",
}


def _scan_char_class(pattern: str, start: int) -> tuple[int, str | None]:
    """Scan a ``[...]`` character class from ``start`` (after ``[``) to its closing ``]``."""
    n = len(pattern)
    i = start
    class_pos = 0
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                return i, "trailing backslash"
            nxt = pattern[i + 1]
            if nxt in "01234567":
                return i, "octal escapes are not supported by Rust regex"
            err = _FORBIDDEN_CLASS_ESCAPES.get(nxt)
            if err is not None:
                return i, err
            i += 2
            class_pos = 2
            continue
        if ch == "]" and class_pos >= 2:
            return i + 1, None
        if ch == "[":
            return i, "unescaped '[' inside character class is not portable to Rust regex"
        if i + 1 < n and pattern[i : i + 2] in _CLASS_OPS:
            return i, f"character class operator {pattern[i : i + 2]!r} diverges in Rust regex"
        class_pos = 1 if (class_pos == 0 and ch == "^") else 2
        i += 1
    return n, "unterminated character class"


def _scan_inline_flags(pattern: str, start: int, extended_stack: list[bool]) -> tuple[int, str | None]:
    """Scan ``(?flags)`` or ``(?flags:...)`` starting at the first flag char."""
    n = len(pattern)
    j = start
    negated = False
    new_ext = extended_stack[-1]
    while j < n and pattern[j] not in {")", ":"}:
        flag = pattern[j]
        if flag not in _RUST_INLINE_FLAGS:
            return j, f"inline regex flag {flag!r} is not supported by Rust regex"
        if flag == "-":
            negated = True
        elif flag == "x":
            new_ext = not negated
        j += 1
    if j >= n:
        return j, "unterminated inline flags"
    if pattern[j] == ")":
        extended_stack[-1] = new_ext
    else:
        extended_stack.append(new_ext)
    return j + 1, None


def _scan_named_group(pattern: str, start: int, extended_stack: list[bool]) -> tuple[int, str | None]:
    """Scan ``(?P...)`` starting right after ``(?P``."""
    if start >= len(pattern):
        return start, "unsupported (?P...) group extension"
    if pattern[start] == "=":
        return start, "named backreferences (?P=...) are not supported by Rust regex"
    if pattern[start] != "<":
        return start, "unsupported (?P...) group extension"
    end_name = pattern.find(">", start + 1)
    if end_name == -1:
        return start, "unterminated named group"
    extended_stack.append(extended_stack[-1])
    return end_name + 1, None


def _scan_group_ext(pattern: str, start: int, extended_stack: list[bool]) -> tuple[int, str | None]:
    """Scan ``(?...)`` starting at ``start`` (at the char right after ``(?``)."""
    n = len(pattern)
    if start >= n:
        return start, "incomplete group extension"
    ext = pattern[start]
    if ext in _FORBIDDEN_GROUP_EXT:
        return start, _FORBIDDEN_GROUP_EXT[ext]
    if ext == "<" and start + 1 < n and pattern[start + 1] in {"=", "!"}:
        return start, "lookbehind assertions are not supported by Rust regex"
    if ext == "P":
        return _scan_named_group(pattern, start + 1, extended_stack)
    if ext == ":":
        extended_stack.append(extended_stack[-1])
        return start + 1, None
    return _scan_inline_flags(pattern, start, extended_stack)


def _scan_escape(pattern: str, i: int) -> tuple[int, str | None]:
    if i + 1 >= len(pattern):
        return i, "trailing backslash"
    nxt = pattern[i + 1]
    if nxt.isdigit():
        return i, "backreferences and octal escapes are not supported by Rust regex"
    err = _FORBIDDEN_ESCAPES.get(nxt)
    return (i, err) if err is not None else (i + 2, None)


def _scan_quantifier(pattern: str, i: int) -> tuple[int, str | None]:
    n = len(pattern)
    ch = pattern[i]
    if ch == "{":
        after, err = _parse_quantifier_brace(pattern, i)
        if err is not None:
            return after, err
        if after < n and pattern[after] == "+":
            return after, "possessive counted quantifier {m,n}+ is not supported by Rust regex"
        return after, None
    if i + 1 < n and pattern[i + 1] == "+":
        return i, f"possessive quantifier {ch}+ is not supported by Rust regex"
    return i + 1, None


def _scan_atom(pattern: str, i: int, extended_stack: list[bool]) -> tuple[int, str | None]:
    n = len(pattern)
    ch = pattern[i]
    if extended_stack[-1] and ch == "#":
        nl = pattern.find("\n", i + 1)
        return (n if nl == -1 else nl + 1), None
    if ch == "\\":
        return _scan_escape(pattern, i)
    if ch == "[":
        return _scan_char_class(pattern, i + 1)
    if ch == "(":
        if i + 1 < n and pattern[i + 1] == "?":
            return _scan_group_ext(pattern, i + 2, extended_stack)
        extended_stack.append(extended_stack[-1])
        return i + 1, None
    if ch == ")":
        if len(extended_stack) > 1:
            extended_stack.pop()
        return i + 1, None
    if ch in {"*", "+", "?", "{"}:
        return _scan_quantifier(pattern, i)
    return i + 1, None


def _rust_regex_incompatibility(pattern: str) -> str | None:
    """Return a reason if ``pattern`` uses Python-only regex syntax rejected or altered by Rust ``regex``."""
    i = 0
    n = len(pattern)
    extended_stack = [False]
    while i < n:
        i, err = _scan_atom(pattern, i, extended_stack)
        if err is not None:
            return err
    return None


def validate_command_regex(pattern: str, pointer: str, *, index: int | None = None) -> None:
    """Validate that ``pattern`` compiles in Python ``re`` and uses only Rust ``regex``-supported syntax."""
    extra: dict[str, str | int] = {} if index is None else {"index": index}
    try:
        re.compile(pattern)
    except re.error as error:
        _fail(pointer, "regex does not compile", error=str(error), **extra)
    incompatibility = _rust_regex_incompatibility(pattern)
    if incompatibility is not None:
        _fail(pointer, "regex is not supported by Rust regex engine", error=incompatibility, **extra)


def _regexes(value: object, pointer: str) -> tuple[str, ...]:
    patterns = _strings(value, pointer)
    for index, pattern in enumerate(patterns):
        validate_command_regex(pattern, f"{pointer}/{index}", index=index)
    return patterns


def _isolation(value: object, pointer: str, *, allow_empty: bool) -> frozenset[str]:
    items = _strings(value, pointer)
    if not items and not allow_empty:
        _fail(pointer, "at least one isolation profile is required")
    if len(set(items)) != len(items):
        _fail(pointer, "items must be unique")
    for index, item in enumerate(items):
        if not (is_builtin_isolation_profile(item) or is_plugin_isolation_profile(item)):
            _fail(f"{pointer}/{index}", "unknown isolation profile")
    return frozenset(items)


def _path_rule(value: object, pointer: str) -> PathRule:
    mapping = _object(value, pointer, ("scope", "pattern", "mount"))
    _require(mapping, pointer, "scope", "pattern")
    scope = _enum(PathScope, mapping["scope"], f"{pointer}/scope")
    pattern = _string(mapping["pattern"], f"{pointer}/pattern", _PATTERN_RE)
    mount = None
    if "mount" in mapping:
        mount = _string(mapping["mount"], f"{pointer}/mount", _MOUNT_RE)
        if scope is not PathScope.WORKTREE:
            _fail(f"{pointer}/mount", "mount is only valid with scope worktree")
    return PathRule(scope, pattern, mount)


def _path_rules(value: object, pointer: str) -> tuple[PathRule, ...]:
    if not isinstance(value, list) or len(cast("list[object]", value)) > 200:
        _fail(pointer, "expected an array of at most 200 path rules")
    return tuple(
        _path_rule(item, f"{pointer}/{index}") for index, item in enumerate(cast("list[object]", value))
    )


def _path_policy(value: object, pointer: str, *, partial: bool) -> PathPolicy | None:
    mapping = _object(value, pointer, ("allow", "deny"))
    if not partial:
        _require(mapping, pointer, "allow", "deny")
    elif not mapping:
        return None
    deny = _path_rules(mapping.get("deny", []), f"{pointer}/deny")
    if "allow" not in mapping:
        return PathPolicy(unrestricted_policy().allow, deny)
    return PathPolicy(_path_rules(mapping["allow"], f"{pointer}/allow"), deny)


def _command_rules(mapping: Mapping[str, object], pointer: str, *, partial: bool) -> tuple[CommandRule, ...]:
    programs = _strings(mapping.get("programs", []), f"{pointer}/programs", _PROGRAM_RE)
    subcommands_doc = mapping.get("subcommands", {})
    if not isinstance(subcommands_doc, Mapping):
        _fail(f"{pointer}/subcommands", "expected an object")
    rules = {program: CommandRule(program, None) for program in programs}
    for program, subs in cast("Mapping[str, object]", subcommands_doc).items():
        _string(program, f"{pointer}/subcommands", _PROGRAM_RE)
        values = _strings(subs, f"{pointer}/subcommands/{program}", _SUBCOMMAND_RE)
        if not values and not partial:
            _fail(f"{pointer}/subcommands/{program}", "at least one subcommand is required")
        if program not in rules:
            rules[program] = CommandRule(program, frozenset(values))
    return tuple(rule for rule in rules.values() if rule.subcommands is None or rule.subcommands)


def _command_policy(value: object, pointer: str) -> CommandPolicy:
    mapping = _object(value, pointer, _COMMAND_KEYS)
    _require(mapping, pointer, *_COMMAND_KEYS)
    return CommandPolicy(
        mode=_enum(CommandMode, mapping["mode"], f"{pointer}/mode"),
        allow=_command_rules(mapping, pointer, partial=False),
        deny_patterns=_regexes(mapping["deny_patterns"], f"{pointer}/deny_patterns"),
        ask_patterns=_regexes(mapping["ask_patterns"], f"{pointer}/ask_patterns"),
        inline_interpreters=frozenset(
            _strings(mapping["inline_interpreters"], f"{pointer}/inline_interpreters", _PROGRAM_RE)
        ),
        trust_inline_interpreters=_bool(
            mapping["trust_inline_interpreters"], f"{pointer}/trust_inline_interpreters"
        ),
    )


def _commands_layer(value: object, pointer: str) -> CommandsLayer:
    mapping = _object(value, pointer, _COMMAND_KEYS)
    listed = "programs" in mapping or "subcommands" in mapping
    trust = mapping.get("trust_inline_interpreters")
    return CommandsLayer(
        mode=None if "mode" not in mapping else _enum(CommandMode, mapping["mode"], f"{pointer}/mode"),
        allow=_command_rules(mapping, pointer, partial=True) if listed else None,
        deny_patterns=_regexes(mapping.get("deny_patterns", []), f"{pointer}/deny_patterns"),
        ask_patterns=_regexes(mapping.get("ask_patterns", []), f"{pointer}/ask_patterns"),
        inline_interpreters=frozenset(
            _strings(mapping.get("inline_interpreters", []), f"{pointer}/inline_interpreters", _PROGRAM_RE)
        ),
        trust_inline_interpreters=None
        if trust is None
        else _bool(trust, f"{pointer}/trust_inline_interpreters"),
    )


def _network(
    value: object, pointer: str, *, partial: bool, composed: bool = False
) -> tuple[NetworkMode | None, tuple[str, ...] | None]:
    mapping = _object(value, pointer, ("mode", "hosts"))
    if not partial:
        _require(mapping, pointer, "mode", "hosts")
    mode = None if "mode" not in mapping else _enum(NetworkMode, mapping["mode"], f"{pointer}/mode")
    hosts = None if "hosts" not in mapping else _strings(mapping["hosts"], f"{pointer}/hosts", _HOST_RE)
    if hosts and mode in {NetworkMode.NONE, NetworkMode.ANY}:
        _fail(f"{pointer}/hosts", "hosts are only valid with mode allowlist")
    if not partial and not composed and mode is NetworkMode.ALLOWLIST and not hosts:
        _fail(f"{pointer}/hosts", "mode allowlist needs at least one host")
    return mode, hosts


def _tools(value: object, pointer: str, *, partial: bool) -> frozenset[str] | None:
    mapping = _object(value, pointer, ("allow",))
    if not partial:
        _require(mapping, pointer, "allow")
    if "allow" not in mapping:
        return None
    return frozenset(_strings(mapping["allow"], f"{pointer}/allow", _TOOL_RE))


def _effects(
    value: object, pointer: str, *, partial: bool
) -> tuple[frozenset[EffectKind] | None, frozenset[EffectKind] | None]:
    mapping = _object(value, pointer, ("allow", "need_approval"))
    if not partial:
        _require(mapping, pointer, "allow", "need_approval")
    allow = None if "allow" not in mapping else _enums(EffectKind, mapping["allow"], f"{pointer}/allow")
    need = (
        None
        if "need_approval" not in mapping
        else _enums(EffectKind, mapping["need_approval"], f"{pointer}/need_approval")
    )
    return allow, need


def _operation_rule(value: object, pointer: str) -> OperationRule:
    mapping = _object(value, pointer, ("decision", "capability", "risk"))
    _require(mapping, pointer, "decision")
    decision = _enum(OperationDecision, mapping["decision"], f"{pointer}/decision")
    capability = None
    if "capability" in mapping:
        capability = _enum(AccessCapability, mapping["capability"], f"{pointer}/capability")
    if (decision is OperationDecision.CAPABILITY) != (capability is not None):
        _fail(f"{pointer}/capability", "capability is given exactly for the capability decision")
    risk = None if "risk" not in mapping else _enum(RiskClass, mapping["risk"], f"{pointer}/risk")
    return rule_from_decision(decision, capability=capability, risk=risk)


def _operations(value: object, pointer: str, *, partial: bool) -> dict[OperationName, OperationRule]:
    mapping = _object(value, pointer, tuple(item.value for item in OperationName))
    if not partial:
        _require(mapping, pointer, *(item.value for item in OperationName))
    return {OperationName(key): _operation_rule(item, f"{pointer}/{key}") for key, item in mapping.items()}


def parse_profile(doc: Mapping[str, object]) -> PolicyProfile:
    """A ``urn:planner:policy:profile:v1`` document -> profile; any defect is ``SCHEMA_INVALID``."""
    mapping = _object(doc, "", _PROFILE_KEYS)
    _require(mapping, "", *sorted(_PROFILE_KEYS))
    if mapping["schema"] != PROFILE_SCHEMA:
        _fail("/schema", f"expected {PROFILE_SCHEMA}")
    profile_id = _string(mapping["id"], "/id", _ID_RE)
    version = _string(mapping["version"], "/version", _SEMVER_RE)
    fs = _object(mapping["fs"], "/fs", ("read", "write"))
    _require(fs, "/fs", "read", "write")
    mode, hosts = _network(mapping["network"], "/network", partial=False)
    allow_effects, need_approval = _effects(mapping["effects"], "/effects", partial=False)
    permissions = PermissionSet(
        fs_read=(cast("PathPolicy", _path_policy(fs["read"], "/fs/read", partial=False)),),
        fs_write=(cast("PathPolicy", _path_policy(fs["write"], "/fs/write", partial=False)),),
        commands=_command_policy(mapping["commands"], "/commands"),
        network=NetworkPolicy(
            cast("NetworkMode", mode), (frozenset(hosts or ()),) if mode is NetworkMode.ALLOWLIST else ()
        ),
        tools=(cast("frozenset[str]", _tools(mapping["tools"], "/tools", partial=False)),),
        operations=_operations(mapping["operations"], "/operations", partial=False),
        external_effects=cast("frozenset[EffectKind]", allow_effects),
        effects_need_approval=cast("frozenset[EffectKind]", need_approval),
        allowed_isolation=_isolation(mapping["allowed_isolation"], "/allowed_isolation", allow_empty=False),
        sources=(f"profile:{profile_id}@{version}",),
    )
    return PolicyProfile(
        id=profile_id,
        version=version,
        description=_string(mapping["description"], "/description"),
        requires_host_flag=_bool(mapping["requires_host_flag"], "/requires_host_flag"),
        permissions=permissions,
    )


def parse_layer(doc: Mapping[str, object], *, source: str) -> PermissionLayer:
    """A ``urn:planner:policy:permission-layer:v1`` document -> layer; absent fields do not narrow."""
    mapping = _object(doc, "", _LAYER_KEYS)
    label = mapping.get("source")
    if label is not None:
        source = f"{source}#{_string(label, '/source')}"
    fs = _object(mapping.get("fs", {}), "/fs", ("read", "write"))
    network = None
    if "network" in mapping:
        mode, hosts = _network(mapping["network"], "/network", partial=True)
        restricts_hosts = hosts is not None and mode in {None, NetworkMode.ALLOWLIST}
        network = NetworkLayer(mode, frozenset(hosts or ()) if restricts_hosts else None)
    allow_effects, need_approval = (
        _effects(mapping["effects"], "/effects", partial=True) if "effects" in mapping else (None, None)
    )
    return PermissionLayer(
        source=source,
        fs_read=None if "read" not in fs else _path_policy(fs["read"], "/fs/read", partial=True),
        fs_write=None if "write" not in fs else _path_policy(fs["write"], "/fs/write", partial=True),
        commands=None if "commands" not in mapping else _commands_layer(mapping["commands"], "/commands"),
        network=network,
        tools=None if "tools" not in mapping else _tools(mapping["tools"], "/tools", partial=True),
        operations=None
        if "operations" not in mapping
        else _operations(mapping["operations"], "/operations", partial=True),
        external_effects=allow_effects,
        effects_need_approval=need_approval,
        allowed_isolation=None
        if "allowed_isolation" not in mapping
        else _isolation(mapping["allowed_isolation"], "/allowed_isolation", allow_empty=True),
    )


def permission_set_from_document(doc: Mapping[str, object]) -> PermissionSet:
    """A ``PermissionSetView`` document -> permission set."""
    mapping = _object(doc, "", _VIEW_KEYS)
    _require(mapping, "", *sorted(_VIEW_KEYS - {"digest"}))
    mode, hosts = _network(mapping["network"], "/network", partial=False, composed=True)
    tools_doc = mapping["tools"]
    if not isinstance(tools_doc, list):
        _fail("/tools", "expected an array of tool lists")
    return PermissionSet(
        fs_read=tuple(
            cast("PathPolicy", _path_policy(item, f"/fs_read/{index}", partial=False))
            for index, item in enumerate(_array(mapping["fs_read"], "/fs_read"))
        ),
        fs_write=tuple(
            cast("PathPolicy", _path_policy(item, f"/fs_write/{index}", partial=False))
            for index, item in enumerate(_array(mapping["fs_write"], "/fs_write"))
        ),
        commands=_command_policy(mapping["commands"], "/commands"),
        network=NetworkPolicy(
            cast("NetworkMode", mode), (frozenset(hosts or ()),) if mode is NetworkMode.ALLOWLIST else ()
        ),
        tools=tuple(
            frozenset(_strings(item, f"/tools/{index}", _TOOL_RE))
            for index, item in enumerate(cast("list[object]", tools_doc))
        ),
        operations=_operations(mapping["operations"], "/operations", partial=False),
        external_effects=_enums(EffectKind, mapping["external_effects"], "/external_effects"),
        effects_need_approval=_enums(EffectKind, mapping["effects_need_approval"], "/effects_need_approval"),
        allowed_isolation=_isolation(mapping["allowed_isolation"], "/allowed_isolation", allow_empty=True),
        sources=_strings(mapping["sources"], "/sources"),
    )


def _array(value: object, pointer: str) -> list[object]:
    if not isinstance(value, list):
        _fail(pointer, "expected an array")
    return cast("list[object]", value)
