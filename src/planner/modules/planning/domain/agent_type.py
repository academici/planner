"""Agent type registry, editor, and immutable profile export for ``orch``."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Literal, NewType, cast
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, ValidationFailed
from planner.kernel.ids import PrincipalId, ScopeId
from planner.kernel.json_types import JsonValue
from planner.modules.extensions.public import SemVer, parse_resource_key

__all__ = [
    "ALLOWED_ISOLATION_PROFILES",
    "ALLOWED_POLICY_PROFILES",
    "HOST_BYPASS_KEYS",
    "SECRET_KEY_NAMES",
    "AgentType",
    "AgentTypeId",
    "AgentTypeSpec",
    "AgentTypeState",
    "ExportedAgentProfile",
    "archive_agent_type",
    "create_agent_type",
    "export_agent_profile",
    "freeze_value",
    "thaw_value",
    "update_agent_type",
]

AgentTypeId = NewType("AgentTypeId", UUID)

ALLOWED_POLICY_PROFILES: Final = frozenset({"read-only", "workspace-write", "restricted"})
ALLOWED_ISOLATION_PROFILES: Final = frozenset({"worktree", "read-only", "inherited", "sandboxed"})
FORBIDDEN_POLICY_PROFILES: Final = frozenset(
    {"trusted-full-access", "trusted_full_access", "unconfined", "bypass", "host-bypass", "root"}
)
FORBIDDEN_ISOLATION_PROFILES: Final = frozenset(
    {"host-unconfined", "privileged", "unconfined", "bypass", "none"}
)

SECRET_KEY_NAMES: Final = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "password",
        "passwd",
        "private_key",
        "credentials",
        "credential",
        "authorization",
        "auth_header",
        "bearer",
        "cookie",
        "session_token",
    }
)

HOST_BYPASS_KEYS: Final = frozenset(
    {
        "inherit_user_global",
        "bypass_host_policy",
        "host_policy_bypass",
        "bypass_policy",
        "disable_host_policy",
        "skip_sandbox",
        "disable_sandbox",
        "disable_approval",
        "allow_unsandboxed",
        "trusted_full_access",
    }
)

_SECRET_VALUE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"secret://", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{8,}", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|REFRESH_TOKEN|PASSWORD|PRIVATE_KEY)\s*=\s*\S+",
        re.IGNORECASE,
    ),
)

_DIGEST_SHA256: Final = re.compile(r"sha256:[0-9a-f]{64}")

_SECRET_KEY_TOKENS: Final = frozenset(
    {
        "token",
        "apikey",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "credential",
        "credentials",
        "authorization",
        "bearer",
        "cookie",
        "cookies",
        "passphrase",
    }
)

_SECRET_KEY_BIGRAMS: Final = frozenset(
    {
        ("api", "key"),
        ("api", "keys"),
        ("api", "token"),
        ("api", "tokens"),
        ("access", "key"),
        ("access", "keys"),
        ("access", "tokens"),
        ("auth", "header"),
        ("auth", "key"),
        ("auth", "token"),
        ("auth", "tokens"),
        ("bearer", "token"),
        ("client", "key"),
        ("encryption", "key"),
        ("master", "key"),
        ("pem", "key"),
        ("private", "key"),
        ("secret", "key"),
        ("session", "tokens"),
        ("signing", "key"),
        ("ssh", "key"),
        ("tls", "key"),
    }
)


class AgentTypeState(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


def freeze_value(value: object) -> object:
    """Recursively convert mutable containers into read-only immutable counterparts."""
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        sorted_items = sorted(mapping.items(), key=lambda x: str(x[0]))
        return MappingProxyType({str(k): freeze_value(v) for k, v in sorted_items})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_value(item) for item in cast("Iterable[object]", value))
    if isinstance(value, set | frozenset):
        return tuple(sorted(str(item) for item in cast("Iterable[object]", value)))
    return value


def thaw_value(value: object) -> JsonValue:
    """Convert frozen values back into plain JSON-serializable copies."""
    if isinstance(value, Mapping):
        mapping = cast("Mapping[str, object]", value)
        return {str(k): thaw_value(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_value(item) for item in cast("Iterable[object]", value)]
    if isinstance(value, bool | int | float | str) or value is None:
        return value
    return str(value)


def _normalize_key(key: str) -> tuple[str, tuple[str, ...]]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    normalized = re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")
    tokens = tuple(part for part in normalized.split("_") if part)
    return normalized, tokens


def _is_secret_key(key: str) -> bool:
    normalized, tokens = _normalize_key(key)
    if normalized in SECRET_KEY_NAMES:
        return True
    if any(tok in _SECRET_KEY_TOKENS for tok in tokens):
        return True
    return any((tokens[idx], tokens[idx + 1]) in _SECRET_KEY_BIGRAMS for idx in range(len(tokens) - 1))


def _check_text_no_secrets(text: str, *, field_path: str) -> None:
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.search(text):
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                f"agent type field {field_path!r} must not embed tokens or secret references",
                details={"field": field_path, "reason": "secret_or_token_forbidden"},
            )


def _validate_structure_no_secrets_or_bypass(value: object, *, path: str) -> None:
    if isinstance(value, str):
        _check_text_no_secrets(value, field_path=path)
        return
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        for raw_key, item in mapping.items():
            key = str(raw_key)
            normalized, _tokens = _normalize_key(key)
            child_path = f"{path}.{key}"
            if _is_secret_key(key):
                raise Forbidden(
                    ErrorCode.FORBIDDEN,
                    f"secret/token key {child_path!r} is forbidden in agent type profiles",
                    details={"field": child_path, "reason": "secret_key_forbidden"},
                )
            if normalized in HOST_BYPASS_KEYS and item is not False and item is not None:
                raise ValidationFailed(
                    ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                    f"host policy bypass flag {child_path!r} must be false or null in agent types",
                    details={"field": child_path, "reason": "host_policy_bypass"},
                )
            if normalized == "policy_profile" and (
                not isinstance(item, str)
                or item in FORBIDDEN_POLICY_PROFILES
                or item not in ALLOWED_POLICY_PROFILES
            ):
                raise ValidationFailed(
                    ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                    f"nested policy_profile {item!r} at {child_path!r} is not permitted for agent types",
                    details={"field": child_path, "policy_profile": str(item)},
                )
            if (
                normalized == "isolation_profile" or (normalized == "profile" and path.endswith(".isolation"))
            ) and (
                not isinstance(item, str)
                or item in FORBIDDEN_ISOLATION_PROFILES
                or item not in ALLOWED_ISOLATION_PROFILES
            ):
                raise ValidationFailed(
                    ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                    f"nested isolation_profile {item!r} at {child_path!r} is not permitted for agent types",
                    details={"field": child_path, "isolation_profile": str(item)},
                )
            _validate_structure_no_secrets_or_bypass(item, path=child_path)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(cast("Iterable[object]", value)):
            _validate_structure_no_secrets_or_bypass(item, path=f"{path}[{idx}]")


def _validate_agent_type_fields(  # noqa: PLR0913 -- validates discrete value fields cleanly
    *,
    key: str,
    role: str,
    title: str,
    description: str,
    result_schema: str,
    model_class: str,
    effort: str,
    required_capabilities: Sequence[str] = (),
    optional_capabilities: Sequence[str] = (),
    isolation_profile: str,
    policy_profile: str,
    permission_layer: Mapping[str, JsonValue],
    prompt: Mapping[str, Sequence[str]],
    context: Mapping[str, JsonValue],
    limits: Mapping[str, int],
) -> None:
    parse_resource_key(key, prompt_block=False)
    for label, text in (
        ("role", role),
        ("title", title),
        ("description", description),
        ("result_schema", result_schema),
        ("model_class", model_class),
        ("effort", effort),
    ):
        if not text.strip():
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"agent type {label} must not be empty",
                details={"field": label},
            )
        _check_text_no_secrets(text, field_path=label)

    for field_name, caps in (
        ("required_capabilities", required_capabilities),
        ("optional_capabilities", optional_capabilities),
    ):
        for idx, cap in enumerate(caps):
            cap_text = str(cap)
            cap_path = f"{field_name}[{idx}]"
            _check_text_no_secrets(cap_text, field_path=cap_path)
            normalized_cap, _ = _normalize_key(cap_text)
            if normalized_cap in HOST_BYPASS_KEYS or cap_text.lower() in FORBIDDEN_POLICY_PROFILES:
                raise ValidationFailed(
                    ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                    f"capability {cap_text!r} at {cap_path!r} is forbidden in agent types",
                    details={"field": cap_path, "reason": "host_policy_bypass"},
                )

    if policy_profile in FORBIDDEN_POLICY_PROFILES or policy_profile not in ALLOWED_POLICY_PROFILES:
        raise ValidationFailed(
            ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
            f"policy_profile {policy_profile!r} is not permitted for agent types",
            details={
                "field": "policy_profile",
                "policy_profile": policy_profile,
                "allowed": cast("list[JsonValue]", sorted(ALLOWED_POLICY_PROFILES)),
            },
        )
    if (
        isolation_profile in FORBIDDEN_ISOLATION_PROFILES
        or isolation_profile not in ALLOWED_ISOLATION_PROFILES
    ):
        raise ValidationFailed(
            ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
            f"isolation_profile {isolation_profile!r} is not permitted for agent types",
            details={
                "field": "isolation_profile",
                "isolation_profile": isolation_profile,
                "allowed": cast("list[JsonValue]", sorted(ALLOWED_ISOLATION_PROFILES)),
            },
        )
    if context.get("inherit_user_global") is not None and context.get("inherit_user_global") is not False:
        raise ValidationFailed(
            ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
            "agent type must not inherit user global client configuration",
            details={"field": "context.inherit_user_global", "reason": "host_policy_bypass"},
        )
    if context.get("repo_instructions") == "constraints":
        sections = context.get("repo_instruction_sections")
        if not isinstance(sections, (list, tuple)) or not sections or "*" in sections:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "repo_instructions='constraints' requires explicit named sections",
                details={"field": "context.repo_instruction_sections"},
            )

    _validate_structure_no_secrets_or_bypass(permission_layer, path="permission_layer")
    _validate_structure_no_secrets_or_bypass(prompt, path="prompt")
    _validate_structure_no_secrets_or_bypass(context, path="context")
    _validate_structure_no_secrets_or_bypass(limits, path="limits")

    timeout = limits.get("timeout_seconds", 0)
    idle_timeout = limits.get("idle_timeout_seconds", 0)
    retries = limits.get("max_result_retries", 0)
    if timeout < 1 or idle_timeout < 1 or retries < 0:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "agent type limits must use positive timeouts and non-negative retries",
            details={"field": "limits"},
        )


@dataclass(frozen=True, slots=True)
class AgentTypeSpec:
    """Authoring payload for creating or updating an ``AgentType``."""

    role: str
    title: str
    description: str
    result_schema: str = "urn:planner:execution:role-result:executor:v1"
    model_class: str = "implementation"
    effort: str = "medium"
    required_capabilities: tuple[str, ...] = ()
    optional_capabilities: tuple[str, ...] = ()
    isolation_profile: str = "worktree"
    policy_profile: str = "workspace-write"
    permission_layer: Mapping[str, JsonValue] = MappingProxyType({})
    prompt: Mapping[str, Sequence[str]] = MappingProxyType({})
    context: Mapping[str, JsonValue] = MappingProxyType({"inherit_user_global": False})
    limits: Mapping[str, int] = MappingProxyType(
        {"timeout_seconds": 1800, "idle_timeout_seconds": 300, "max_result_retries": 2}
    )
    llm: bool = True


@dataclass(frozen=True, slots=True)
class AgentType:
    """Registry aggregate representing a versioned, policy-bounded agent type."""

    id: AgentTypeId
    scope_id: ScopeId
    key: str
    version: int
    state: AgentTypeState
    role: str
    title: str
    description: str
    result_schema: str
    model_class: str
    effort: str
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple[str, ...]
    isolation_profile: str
    policy_profile: str
    permission_layer: Mapping[str, JsonValue]
    prompt: Mapping[str, tuple[str, ...]]
    context: Mapping[str, JsonValue]
    limits: Mapping[str, int]
    llm: bool
    created_by: PrincipalId
    created_at: datetime
    updated_by: PrincipalId
    updated_at: datetime

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "agent type version must be >= 1")
        norm_context = copy.deepcopy(dict(self.context))
        if "inherit_user_global" not in norm_context:
            norm_context["inherit_user_global"] = False
        _validate_agent_type_fields(
            key=self.key,
            role=self.role,
            title=self.title,
            description=self.description,
            result_schema=self.result_schema,
            model_class=self.model_class,
            effort=self.effort,
            required_capabilities=self.required_capabilities,
            optional_capabilities=self.optional_capabilities,
            isolation_profile=self.isolation_profile,
            policy_profile=self.policy_profile,
            permission_layer=self.permission_layer,
            prompt=self.prompt,
            context=norm_context,
            limits=self.limits,
        )
        object.__setattr__(
            self,
            "required_capabilities",
            tuple(sorted({str(cap) for cap in self.required_capabilities if str(cap).strip()})),
        )
        object.__setattr__(
            self,
            "optional_capabilities",
            tuple(sorted({str(cap) for cap in self.optional_capabilities if str(cap).strip()})),
        )
        object.__setattr__(
            self,
            "permission_layer",
            cast("Mapping[str, JsonValue]", freeze_value(self.permission_layer)),
        )
        object.__setattr__(
            self,
            "prompt",
            MappingProxyType({str(k): tuple(str(v) for v in vs) for k, vs in sorted(self.prompt.items())}),
        )
        object.__setattr__(
            self,
            "context",
            cast("Mapping[str, JsonValue]", freeze_value(norm_context)),
        )
        object.__setattr__(
            self,
            "limits",
            MappingProxyType({str(k): int(v) for k, v in sorted(self.limits.items())}),
        )


def create_agent_type(
    agent_type_id: AgentTypeId,
    scope_id: ScopeId,
    key: str,
    spec: AgentTypeSpec,
    *,
    actor: PrincipalId,
    now: datetime,
) -> AgentType:
    """Create a new active ``AgentType`` at version 1."""
    return AgentType(
        id=agent_type_id,
        scope_id=scope_id,
        key=key,
        version=1,
        state=AgentTypeState.ACTIVE,
        role=spec.role,
        title=spec.title,
        description=spec.description,
        result_schema=spec.result_schema,
        model_class=spec.model_class,
        effort=spec.effort,
        required_capabilities=spec.required_capabilities,
        optional_capabilities=spec.optional_capabilities,
        isolation_profile=spec.isolation_profile,
        policy_profile=spec.policy_profile,
        permission_layer=spec.permission_layer,
        prompt={str(k): tuple(str(v) for v in vs) for k, vs in spec.prompt.items()},
        context=spec.context,
        limits=spec.limits,
        llm=spec.llm,
        created_by=actor,
        created_at=now,
        updated_by=actor,
        updated_at=now,
    )


def update_agent_type(
    current: AgentType,
    spec: AgentTypeSpec,
    *,
    expected_version: int,
    actor: PrincipalId,
    now: datetime,
) -> AgentType:
    """Update an active ``AgentType``, enforcing optimistic CAS on ``version``."""
    if current.state is AgentTypeState.ARCHIVED:
        raise Conflict(
            ErrorCode.INVALID_TRANSITION,
            "cannot edit an archived agent type",
            details={"agent_type_id": str(current.id), "key": current.key},
        )
    if current.version != expected_version:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            f"agent type version mismatch: expected {expected_version}, found {current.version}",
            details={
                "agent_type_id": str(current.id),
                "expected_version": expected_version,
                "actual_version": current.version,
            },
        )
    return AgentType(
        id=current.id,
        scope_id=current.scope_id,
        key=current.key,
        version=current.version + 1,
        state=current.state,
        role=spec.role,
        title=spec.title,
        description=spec.description,
        result_schema=spec.result_schema,
        model_class=spec.model_class,
        effort=spec.effort,
        required_capabilities=spec.required_capabilities,
        optional_capabilities=spec.optional_capabilities,
        isolation_profile=spec.isolation_profile,
        policy_profile=spec.policy_profile,
        permission_layer=spec.permission_layer,
        prompt={str(k): tuple(str(v) for v in vs) for k, vs in spec.prompt.items()},
        context=spec.context,
        limits=spec.limits,
        llm=spec.llm,
        created_by=current.created_by,
        created_at=current.created_at,
        updated_by=actor,
        updated_at=now,
    )


def archive_agent_type(
    current: AgentType,
    *,
    expected_version: int,
    actor: PrincipalId,
    now: datetime,
) -> AgentType:
    """Archive an ``AgentType`` safely."""
    if current.version != expected_version:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            f"agent type version mismatch: expected {expected_version}, found {current.version}",
            details={
                "agent_type_id": str(current.id),
                "expected_version": expected_version,
                "actual_version": current.version,
            },
        )
    if current.state is AgentTypeState.ARCHIVED:
        return current
    return AgentType(
        id=current.id,
        scope_id=current.scope_id,
        key=current.key,
        version=current.version + 1,
        state=AgentTypeState.ARCHIVED,
        role=current.role,
        title=current.title,
        description=current.description,
        result_schema=current.result_schema,
        model_class=current.model_class,
        effort=current.effort,
        required_capabilities=current.required_capabilities,
        optional_capabilities=current.optional_capabilities,
        isolation_profile=current.isolation_profile,
        policy_profile=current.policy_profile,
        permission_layer=current.permission_layer,
        prompt=current.prompt,
        context=current.context,
        limits=current.limits,
        llm=current.llm,
        created_by=current.created_by,
        created_at=current.created_at,
        updated_by=actor,
        updated_at=now,
    )


@dataclass(frozen=True, slots=True)
class ExportedAgentProfile:
    """Immutable pure-data agent profile exported by ``planner`` for ``orch`` consumption.

    Contains no tokens, credentials, runtime callbacks, or host policy bypasses.
    """

    schema_version: Literal["v1"]
    agent_type_id: str
    key: str
    type_version: int
    version: str
    role: str
    title: str
    description: str
    result_schema: str
    routing: Mapping[str, object]
    isolation: Mapping[str, object]
    permissions: Mapping[str, object]
    prompt: Mapping[str, object]
    context: Mapping[str, object]
    limits: Mapping[str, int]
    llm: bool
    inherit_user_global: Literal[False]
    host_policy_bypass: Literal[False]
    profile_digest: str

    def __post_init__(self) -> None:
        if not _DIGEST_SHA256.fullmatch(self.profile_digest):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid exported profile_digest")
        if self.inherit_user_global is not False or self.host_policy_bypass is not False:
            raise ValidationFailed(
                ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                "exported agent profile must disable inherit_user_global and host_policy_bypass",
            )
        object.__setattr__(self, "routing", cast("Mapping[str, object]", freeze_value(self.routing)))
        object.__setattr__(self, "isolation", cast("Mapping[str, object]", freeze_value(self.isolation)))
        object.__setattr__(self, "permissions", cast("Mapping[str, object]", freeze_value(self.permissions)))
        object.__setattr__(self, "prompt", cast("Mapping[str, object]", freeze_value(self.prompt)))
        object.__setattr__(self, "context", cast("Mapping[str, object]", freeze_value(self.context)))
        object.__setattr__(
            self,
            "limits",
            MappingProxyType({str(k): int(v) for k, v in sorted(self.limits.items())}),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh mutable JSON dictionary copy (internal frozen state remains untouched)."""
        return {
            "schema_version": self.schema_version,
            "agent_type_id": self.agent_type_id,
            "key": self.key,
            "type_version": self.type_version,
            "version": self.version,
            "role": self.role,
            "title": self.title,
            "description": self.description,
            "result_schema": self.result_schema,
            "routing": thaw_value(self.routing),
            "isolation": thaw_value(self.isolation),
            "permissions": thaw_value(self.permissions),
            "prompt": thaw_value(self.prompt),
            "context": thaw_value(self.context),
            "limits": thaw_value(self.limits),
            "llm": self.llm,
            "inherit_user_global": self.inherit_user_global,
            "host_policy_bypass": self.host_policy_bypass,
            "profile_digest": self.profile_digest,
        }

    def to_resource_ref(self) -> dict[str, Any]:
        """Build an ``ai_core`` v1 ``ResourceRef(kind='profile')`` pointing at this exported profile."""
        return {
            "schema_version": "v1",
            "kind": "profile",
            "uri": f"planner://agent-types/{self.key}/v{self.type_version}",
            "digest": self.profile_digest,
            "media_type": "application/json",
            "version": self.version,
        }


def _check_host_ceiling(agent_type: AgentType, ceiling: Mapping[str, object] | None) -> None:
    if ceiling is None:
        return
    allowed_policies = ceiling.get("allowed_policy_profiles")
    if isinstance(allowed_policies, (list, tuple, set, frozenset)):
        allowed_set = {str(item) for item in cast("Iterable[object]", allowed_policies)}
        if agent_type.policy_profile not in allowed_set:
            raise ValidationFailed(
                ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                f"policy_profile {agent_type.policy_profile!r} exceeds host policy ceiling",
                details={
                    "policy_profile": agent_type.policy_profile,
                    "allowed": cast("list[JsonValue]", sorted(allowed_set)),
                },
            )
    allowed_isolation = ceiling.get("allowed_isolation_profiles")
    if isinstance(allowed_isolation, (list, tuple, set, frozenset)):
        allowed_iso = {str(item) for item in cast("Iterable[object]", allowed_isolation)}
        if agent_type.isolation_profile not in allowed_iso:
            raise ValidationFailed(
                ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
                f"isolation_profile {agent_type.isolation_profile!r} exceeds host policy ceiling",
                details={
                    "isolation_profile": agent_type.isolation_profile,
                    "allowed": cast("list[JsonValue]", sorted(allowed_iso)),
                },
            )
    max_timeout = ceiling.get("max_timeout_seconds")
    if isinstance(max_timeout, int) and agent_type.limits.get("timeout_seconds", 0) > max_timeout:
        raise ValidationFailed(
            ErrorCode.EXTENSION_WIDENS_PERMISSIONS,
            f"timeout_seconds {agent_type.limits.get('timeout_seconds')} exceeds host max {max_timeout}",
            details={"timeout_seconds": agent_type.limits.get("timeout_seconds"), "max": max_timeout},
        )


def export_agent_profile(
    agent_type: AgentType,
    *,
    host_policy_ceiling: Mapping[str, object] | None = None,
) -> ExportedAgentProfile:
    """Export an ``AgentType`` as an immutable data profile for ``orch`` without secrets or host bypass."""
    _validate_agent_type_fields(
        key=agent_type.key,
        role=agent_type.role,
        title=agent_type.title,
        description=agent_type.description,
        result_schema=agent_type.result_schema,
        model_class=agent_type.model_class,
        effort=agent_type.effort,
        required_capabilities=agent_type.required_capabilities,
        optional_capabilities=agent_type.optional_capabilities,
        isolation_profile=agent_type.isolation_profile,
        policy_profile=agent_type.policy_profile,
        permission_layer=agent_type.permission_layer,
        prompt=agent_type.prompt,
        context=agent_type.context,
        limits=agent_type.limits,
    )
    _check_host_ceiling(agent_type, host_policy_ceiling)

    semver_str = str(SemVer(agent_type.version, 0, 0))
    context_body = dict(cast("Mapping[str, object]", thaw_value(agent_type.context)))
    context_body["inherit_user_global"] = False

    permissions_body: dict[str, object] = {
        "policy_profile": agent_type.policy_profile,
    }
    if agent_type.permission_layer:
        permissions_body["layer"] = thaw_value(agent_type.permission_layer)

    routing_body: dict[str, object] = {
        "model_class": agent_type.model_class,
        "effort": agent_type.effort,
        "required_capabilities": list(agent_type.required_capabilities),
        "optional_capabilities": list(agent_type.optional_capabilities),
    }
    isolation_body: dict[str, object] = {"profile": agent_type.isolation_profile}
    prompt_body = thaw_value(agent_type.prompt)
    limits_body = dict(agent_type.limits)

    canonical_payload = {
        "schema_version": "v1",
        "agent_type_id": str(agent_type.id),
        "key": agent_type.key,
        "type_version": agent_type.version,
        "version": semver_str,
        "role": agent_type.role,
        "title": agent_type.title,
        "description": agent_type.description,
        "result_schema": agent_type.result_schema,
        "routing": routing_body,
        "isolation": isolation_body,
        "permissions": permissions_body,
        "prompt": prompt_body,
        "context": context_body,
        "limits": limits_body,
        "llm": agent_type.llm,
        "inherit_user_global": False,
        "host_policy_bypass": False,
    }
    encoded = json.dumps(canonical_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    profile_digest = f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"

    return ExportedAgentProfile(
        schema_version="v1",
        agent_type_id=str(agent_type.id),
        key=agent_type.key,
        type_version=agent_type.version,
        version=semver_str,
        role=agent_type.role,
        title=agent_type.title,
        description=agent_type.description,
        result_schema=agent_type.result_schema,
        routing=routing_body,
        isolation=isolation_body,
        permissions=permissions_body,
        prompt=cast("Mapping[str, object]", prompt_body),
        context=context_body,
        limits=limits_body,
        llm=agent_type.llm,
        inherit_user_global=False,
        host_policy_bypass=False,
        profile_digest=profile_digest,
    )
