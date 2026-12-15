"""Effective permissions composition from configuration and narrowing via ``orch-policy``.

``compose_effective`` = profile ∩ ceiling ∩ restrictions of every level ∩ role layer ∩ task layer.
Narrowing executes through ``narrow_all`` -> ``orch_native.evaluate_host_policy``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from functools import lru_cache
from importlib import resources
from typing import Protocol, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, ValidationFailed
from planner.kernel.isolation import IsolationProfile
from planner.kernel.json_types import JsonValue
from planner.modules.policy.domain.commands import CommandMode, CommandsLayer
from planner.modules.policy.domain.network import NetworkLayer, NetworkMode
from planner.modules.policy.domain.operations import (
    AccessCapability,
    OperationName,
    OperationRule,
    TaskAuthority,
)
from planner.modules.policy.domain.paths import PathPolicy, PathRule, PathScope, unrestricted_policy
from planner.modules.policy.domain.permission_set import PermissionLayer, PermissionSet, narrow_all
from planner.modules.policy.domain.profiles import (
    BUILTIN_PROFILE_IDS,
    PolicyProfile,
    parse_layer,
    parse_profile,
)
from planner.modules.policy.domain.tool_intent import EffectKind
from planner.platform.config.sources.document import decode_document

__all__ = [
    "PROJECT_FULL_ACCESS",
    "SHELL_FREE_TOOLS",
    "ConfigReader",
    "builtin_profiles",
    "ceiling_layer",
    "compose_effective",
    "denylist_pattern",
    "forbidden_paths_layer",
    "read_only_layer",
    "resolve_profile",
    "restriction_layers",
    "task_authority_from",
]

SHELL_FREE_TOOLS = frozenset(
    {"fs.read", "fs.write", "fs.edit", "fs.delete", "web.fetch", "web.search", "mcp:*"}
)

PROJECT_FULL_ACCESS = "project-full-access"


class ConfigReader(Protocol):
    """The part of ``EffectiveConfig`` composition reads (tests pass a mapping-backed fake)."""

    def get(self, key: str) -> JsonValue | None: ...


@lru_cache(maxsize=1)
def builtin_profiles() -> Mapping[str, PolicyProfile]:
    """Profiles available to both task execution and interactive sessions."""
    return {profile_id: _builtin_profile(profile_id) for profile_id in BUILTIN_PROFILE_IDS}


@lru_cache(maxsize=len(BUILTIN_PROFILE_IDS) + 1)
def _builtin_profile(profile_id: str) -> PolicyProfile:
    profile = parse_profile(_builtin_profile_document(profile_id))
    if profile.id != profile_id:
        raise ValueError(f"built-in profile file {profile_id}.toml declares id {profile.id!r}")
    return profile


def _builtin_profile_document(profile_id: str) -> Mapping[str, object]:
    folder = resources.files("planner.modules.policy").joinpath("profiles")
    text = folder.joinpath(f"{profile_id}.toml").read_text(encoding="utf-8")
    return decode_document(text, "toml")


@lru_cache(maxsize=1)
def read_only_layer() -> PermissionLayer:
    """Apply the built-in read-only policy without replacing a selected profile."""
    doc = _builtin_profile_document("read-only")
    fields = ("allowed_isolation", "fs", "commands", "network", "tools", "effects", "operations")
    return parse_layer({key: doc[key] for key in fields}, source=f"profile:read-only@{doc['version']}")


def _list(config: ConfigReader, key: str) -> list[JsonValue]:
    value = config.get(key)
    return cast("list[JsonValue]", value) if isinstance(value, list) else []


def resolve_profile(config: ConfigReader, profile_id: str, *, interactive: bool = False) -> PolicyProfile:
    custom = config.get("policy.profiles")
    if isinstance(custom, Mapping) and set(custom) & set(BUILTIN_PROFILE_IDS):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            "custom policy profiles cannot shadow built-in profiles",
            details={"reason": "builtin_profile_shadow"},
        )
    builtin = builtin_profiles().get(profile_id)
    if builtin is not None:
        return builtin
    documents: Mapping[str, JsonValue] = (
        cast("Mapping[str, JsonValue]", custom) if isinstance(custom, Mapping) else {}
    )
    if interactive and profile_id == PROJECT_FULL_ACCESS and profile_id not in documents:
        return _builtin_profile(profile_id)
    document = documents.get(profile_id)
    if not isinstance(document, Mapping):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            f"unknown policy profile {profile_id!r}",
            details={"profile_id": profile_id, "reason": "unknown_profile"},
        )
    profile = parse_profile(cast("Mapping[str, object]", document))
    if profile.id != profile_id:
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            f"policy profile {profile_id!r} declares id {profile.id!r}",
            details={"profile_id": profile_id, "reason": "profile_id_mismatch"},
        )
    return profile


def denylist_pattern(prefix: str) -> str:
    """``policy.ceiling.commands_denylist`` prefix -> Rust- and Python-compatible deny regex."""
    return r"(?:^|[;&|(]\s*)" + re.escape(prefix) + r"(?:\s|$|[;&|)])"


def ceiling_layer(config: ConfigReader) -> PermissionLayer:
    shell = config.get("policy.ceiling.shell") is not False
    network = config.get("policy.ceiling.network")
    return PermissionLayer(
        source="ceiling",
        commands=CommandsLayer(
            mode=None if shell else CommandMode.NONE,
            deny_patterns=tuple(
                denylist_pattern(str(item)) for item in _list(config, "policy.ceiling.commands_denylist")
            ),
        ),
        network=NetworkLayer(
            mode=NetworkMode(network) if isinstance(network, str) else NetworkMode.NONE,
            hosts=frozenset(str(host) for host in _list(config, "policy.ceiling.network_allowlist")),
        ),
        tools=None if shell else SHELL_FREE_TOOLS,
        external_effects=frozenset(
            EffectKind(str(item)) for item in _list(config, "policy.ceiling.external_effects")
        ),
        effects_need_approval=frozenset(
            EffectKind(str(item)) for item in _list(config, "policy.approval.required_for")
        ),
        allowed_isolation=frozenset(str(item) for item in _list(config, "policy.ceiling.isolation_profiles")),
    )


def _restriction_sources(config: ConfigReader, count: int) -> tuple[str, ...]:
    from planner.platform.config.effective import EffectiveConfig

    fallback = tuple(f"restriction:{index}" for index in range(count))
    if not isinstance(config, EffectiveConfig):
        return fallback
    labels: list[str] = []
    for item in config.provenance("policy.restrictions").trace:
        contribution = item.contribution
        if item.status in {"winner", "used"} and isinstance(contribution.value, list):
            level = contribution.layer.level.value
            labels.extend(f"restriction:{level}:{index}" for index in range(len(contribution.value)))
    return tuple(labels) if len(labels) == count else fallback


def restriction_layers(config: ConfigReader) -> tuple[PermissionLayer, ...]:
    documents = _list(config, "policy.restrictions")
    sources = _restriction_sources(config, len(documents))
    layers: list[PermissionLayer] = []
    for source, document in zip(sources, documents, strict=True):
        if not isinstance(document, Mapping):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "a restriction must be a permission layer",
                details={"source": source},
            )
        layers.append(parse_layer(cast("Mapping[str, object]", document), source=source))
    return tuple(layers)


def compose_effective(
    config: ConfigReader,
    *,
    profile_id: str | None,
    role_layer: PermissionLayer | None,
    task_layer: PermissionLayer | None,
    allow_unconfined: bool,
    interactive: bool = False,
    interactive_git_hosts: frozenset[str] = frozenset(),
    interactive_git_push: bool = False,
) -> PermissionSet:
    default_key = "policy.interactive.profile" if interactive else "policy.default_profile"
    chosen = profile_id or config.get(default_key)
    if not isinstance(chosen, str):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            "no policy profile is configured",
            details={"profile_id": None, "reason": "unknown_profile"},
        )
    profile = resolve_profile(config, chosen, interactive=interactive)
    if profile.requires_host_flag and not allow_unconfined:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            f"profile {profile.id} needs policy.host.allow_unconfined on this host",
            details={"reason": "unconfined_not_allowed_on_host", "profile_id": profile.id},
        )
    base = profile.permissions
    if interactive and profile is _builtin_profile(PROJECT_FULL_ACCESS):
        base = replace(base, sources=(*base.sources, "interactive-project-full-files"))
    if not allow_unconfined:
        base = PermissionSet(
            fs_read=base.fs_read,
            fs_write=base.fs_write,
            commands=base.commands,
            network=base.network,
            tools=base.tools,
            operations=base.operations,
            external_effects=base.external_effects,
            effects_need_approval=base.effects_need_approval,
            allowed_isolation=base.allowed_isolation - {IsolationProfile.NONE.value},
            sources=base.sources,
        )
    ceiling = ceiling_layer(config)
    if interactive and interactive_git_hosts:
        base, ceiling = _interactive_git_network(config, profile, base, ceiling, interactive_git_hosts)
        if interactive_git_push and profile is _builtin_profile(PROJECT_FULL_ACCESS):
            base, ceiling = _interactive_push(config, base, ceiling)
    return narrow_all(base, (ceiling, *restriction_layers(config), role_layer, task_layer))


def _interactive_push(
    config: ConfigReader, base: PermissionSet, ceiling: PermissionLayer
) -> tuple[PermissionSet, PermissionLayer]:
    from planner.platform.config.effective import EffectiveConfig

    if not isinstance(config, EffectiveConfig):
        return base, ceiling
    push = {EffectKind.GIT_PUSH}
    external = config.provenance("policy.ceiling.external_effects")
    approvals = config.provenance("policy.approval.required_for")
    if (
        external.winner is not None
        and external.winner.level.value == "default"
        and external.locked_by is None
    ):
        ceiling = replace(ceiling, external_effects=(ceiling.external_effects or frozenset()) | push)
    if approvals.locked_by is None and all(
        entry.contribution.layer.level.value == "default"
        for entry in approvals.trace
        if entry.status in {"used", "winner"}
    ):
        ceiling = replace(
            ceiling, effects_need_approval=(ceiling.effects_need_approval or frozenset()) - push
        )
    return (
        replace(
            base,
            operations={**base.operations, OperationName.GIT_PUSH: OperationRule()},
            effects_need_approval=base.effects_need_approval - push,
        ),
        ceiling,
    )


def _interactive_git_network(
    config: ConfigReader,
    profile: PolicyProfile,
    base: PermissionSet,
    ceiling: PermissionLayer,
    hosts: frozenset[str],
) -> tuple[PermissionSet, PermissionLayer]:
    from planner.platform.config.effective import EffectiveConfig

    if (
        profile.id not in {"workspace-contained", PROJECT_FULL_ACCESS}
        or profile is not _builtin_profile(profile.id)
        or not isinstance(config, EffectiveConfig)
        or ceiling.network is None
    ):
        return base, ceiling
    key = "policy.ceiling.network_allowlist"
    provenance = config.provenance(key)
    if (
        provenance.winner is not None
        and provenance.winner.level.value == "default"
        and provenance.locked_by is None
    ):
        ceiling = replace(ceiling, network=replace(ceiling.network, hosts=hosts))
    network = replace(base.network, hosts=tuple(allowed | hosts for allowed in base.network.hosts))
    return replace(base, network=network), ceiling


def task_authority_from(
    config: ConfigReader,
    *,
    write_scope: tuple[PathRule, ...] | None,
    delete_scope: Sequence[PathRule] = (),
) -> TaskAuthority:
    """Authority of one task: its scopes plus configured operations and granted ∩ allowed capabilities."""
    allowed = {str(item) for item in _list(config, "policy.access_capabilities.allowed")}
    granted = {str(item) for item in _list(config, "policy.access_capabilities.granted")}
    return TaskAuthority(
        write_scope=write_scope,
        delete_scope=tuple(delete_scope),
        operations=frozenset(
            OperationName(str(item)) for item in _list(config, "policy.task_authority.operations")
        ),
        capabilities=frozenset(AccessCapability(item) for item in sorted(allowed & granted)),
    )


def forbidden_paths_layer(forbidden: Sequence[tuple[str, str]], *, source: str) -> PermissionLayer:
    """Task layer: each ``(mount, pattern)`` of ``forbidden_paths`` is denied for writing."""
    deny = tuple(PathRule(PathScope.WORKTREE, pattern, mount or None) for mount, pattern in forbidden)
    return PermissionLayer(source=source, fs_write=PathPolicy(unrestricted_policy().allow, deny))
