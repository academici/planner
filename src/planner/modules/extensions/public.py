"""Public facade of the lightweight extensions module.

Provides digest/version-pinned resource registration and resolution, built-in planner
skills/templates/profiles/workflows loading, ``planner-skills-bundle`` construction/verification,
and read-only extension resolution without a skill catalog manager or installer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import NotFound, PreconditionFailed
from planner.modules.extensions.application.bundle import (
    PlannerSkillsBundle,
    build_planner_skills_bundle,
    builtin_resources_root,
    load_builtin_resources,
)
from planner.modules.extensions.application.resolving import (
    active_decision,
    builtin_resource_view,
    chosen_pack_versions,
    decide,
    resolved_keys,
    resource_version_view,
    selected_packs,
)
from planner.modules.extensions.domain.agent_profile import (
    AgentPermissions,
    AgentProfile,
    ContextPolicySpec,
    PromptPlan,
    RoleLimits,
    parse_agent_profile,
    require_role,
)
from planner.modules.extensions.domain.agent_profile import default_profile_key as _default_profile_key
from planner.modules.extensions.domain.bundle import (
    BUILTIN_AGENT_PROFILE_KEYS,
    BUILTIN_PLAN_TEMPLATE_KEYS,
    BUILTIN_SKILL_KEYS,
    BUILTIN_WORKFLOW_KEYS,
    PLANNER_BUNDLE_ID,
    PLANNER_BUNDLE_LICENSE,
    PLANNER_BUNDLE_PUBLISHER,
    BuiltinAgentProfile,
    BuiltinPlanTemplate,
    BuiltinResources,
    BuiltinSkillResource,
    BuiltinWorkflow,
    SkillBundleEntry,
    SkillBundleManifest,
    verify_planner_skills_bundle,
)
from planner.modules.extensions.domain.digest_rules import digest_lines
from planner.modules.extensions.domain.keys import (
    PackId,
    PackSlug,
    PackVersionId,
    ResourceId,
    ResourceKey,
    SemVer,
    VersionConstraint,
    parse_resource_key,
    uuid5_from_parts,
)
from planner.modules.extensions.domain.kinds import KindSpec, ResourceKind
from planner.modules.extensions.domain.pack import (
    ExclusiveGroup,
    PackManifest,
    PackPins,
    PackState,
    PackTrust,
)
from planner.modules.extensions.domain.pinned_registry import (
    PinnedResource,
    PinnedResourceId,
    PinnedResourceRegistry,
)
from planner.modules.extensions.domain.resolution import require_chosen
from planner.modules.extensions.domain.resource import (
    ResourceRef,
    ResourceVersion,
    RuntimeCatalogEntry,
    RuntimeCatalogView,
)
from planner.modules.extensions.generated.views import ResourceVersionView
from planner.modules.extensions.ports import (
    PackRepository,
    PinnedResourceRepository,
    ResourceRepository,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from planner.kernel.ids import PrincipalId, ResourceVersionId, ScopeId
    from planner.kernel.ports_uow import UnitOfWork
    from planner.kernel.scopes import ScopeRef
    from planner.platform.config import EffectiveConfig

__all__ = [
    "BUILTIN_AGENT_PROFILE_KEYS",
    "BUILTIN_PLAN_TEMPLATE_KEYS",
    "BUILTIN_SKILL_KEYS",
    "BUILTIN_WORKFLOW_KEYS",
    "PLANNER_BUNDLE_ID",
    "PLANNER_BUNDLE_LICENSE",
    "PLANNER_BUNDLE_PUBLISHER",
    "AgentPermissions",
    "AgentProfile",
    "BuiltinAgentProfile",
    "BuiltinPlanTemplate",
    "BuiltinResources",
    "BuiltinSkillResource",
    "BuiltinWorkflow",
    "ContextPolicySpec",
    "ExclusiveGroup",
    "KindSpec",
    "PackId",
    "PackManifest",
    "PackPins",
    "PackSlug",
    "PackState",
    "PackTrust",
    "PackVersionId",
    "PinnedResource",
    "PinnedResourceId",
    "PinnedResourceRegistry",
    "PlannerSkillsBundle",
    "PromptPlan",
    "ResourceId",
    "ResourceKey",
    "ResourceKind",
    "ResourceRef",
    "ResourceVersion",
    "ResourceVersionView",
    "RoleLimits",
    "RuntimeCatalogEntry",
    "RuntimeCatalogView",
    "SemVer",
    "SkillBundleEntry",
    "SkillBundleManifest",
    "VersionConstraint",
    "build_planner_skills_bundle",
    "builtin_resources_root",
    "chosen_pack_versions",
    "default_profile_key",
    "exclusive_groups",
    "get_resource_version",
    "known_keys",
    "list_pinned_resources",
    "list_resolved",
    "load_agent_profile",
    "load_builtin_resources",
    "parse_agent_profile",
    "parse_resource_key",
    "pin_resource",
    "pinned_pack_versions",
    "require_role",
    "resolve_pinned_resource",
    "resolve_resource",
    "runtime_catalog",
    "select_agent_profile",
    "verify_planner_skills_bundle",
]


def _resolved_id(
    uow: UnitOfWork, kind: ResourceKind, key: ResourceKey, *, config: EffectiveConfig, pins: PackPins | None
) -> ResourceVersionId:
    decision, _diagnostics, missing = decide(uow, kind, key, config=config, pins=pins)
    return require_chosen(decision, missing_packs=missing).id


def resolve_resource(
    uow: UnitOfWork,
    kind: ResourceKind,
    key: ResourceKey,
    *,
    config: EffectiveConfig,
    pins: PackPins | None = None,
) -> ResourceVersionView:
    decision, _diagnostics, missing = decide(uow, kind, key, config=config, pins=pins)
    if decision.chosen is None and not decision.candidates:
        builtin = builtin_resource_view(kind, key)
        if builtin is not None:
            return builtin
    chosen = require_chosen(decision, missing_packs=missing)
    return resource_version_view(uow, chosen.id)


def get_resource_version(
    uow: UnitOfWork, version_id: ResourceVersionId, *, include_bodies: bool = False
) -> ResourceVersionView:
    return resource_version_view(uow, version_id, include_bodies=include_bodies)


def known_keys(
    uow: UnitOfWork, kind: ResourceKind, *, config: EffectiveConfig, pins: PackPins | None = None
) -> frozenset[ResourceKey]:
    return frozenset(resolved_keys(uow, kind, config=config, pins=pins))


def list_resolved(
    uow: UnitOfWork, kind: ResourceKind, *, config: EffectiveConfig, pins: PackPins | None = None
) -> tuple[ResourceVersionView, ...]:
    """Return every resolved resource of a kind; keys whose stored candidates are quarantined are skipped."""
    found: list[ResourceVersionView] = []
    for key in resolved_keys(uow, kind, config=config, pins=pins):
        version_id = active_decision(uow, kind, key, config=config, pins=pins)
        if version_id is not None:
            found.append(resource_version_view(uow, version_id))
    return tuple(found)


def pinned_pack_versions(uow: UnitOfWork, *, config: EffectiveConfig) -> PackPins:
    choices, missing = chosen_pack_versions(uow, config)
    if missing:
        raise NotFound(
            ErrorCode.NOT_FOUND,
            "no fitting version of an enabled pack is installed",
            details={"kind": "pack_version", "pack": sorted(missing)[0]},
        )
    return {choice.slug: choice.version_id for choice in choices}


def load_agent_profile(uow: UnitOfWork, version_id: ResourceVersionId) -> AgentProfile:
    view = resource_version_view(uow, version_id)
    if view.kind.value != ResourceKind.AGENT_PROFILE.value:
        raise PreconditionFailed(
            ErrorCode.EXTENSION_INCOMPATIBLE,
            "the resource version is not an agent profile",
            details={"reason": "not_an_agent_profile", "kind": view.kind.value, "key": view.key},
        )
    return parse_agent_profile(view.manifest)


def select_agent_profile(
    uow: UnitOfWork,
    role: str,
    *,
    stage_profile: ResourceKey | None,
    config: EffectiveConfig,
    pins: PackPins | None = None,
) -> ResourceVersionView:
    profiles = cast("Mapping[str, str]", config.get("extensions.role_profiles"))
    key = stage_profile or profiles.get(role) or _default_profile_key(role)
    view = resolve_resource(uow, ResourceKind.AGENT_PROFILE, key, config=config, pins=pins)
    require_role(view.manifest.get("role"), key=key, expected=role)
    return view


def default_profile_key(role: str) -> ResourceKey:
    return _default_profile_key(role)


def exclusive_groups(
    uow: UnitOfWork, *, config: EffectiveConfig, pins: PackPins | None = None
) -> Mapping[str, ExclusiveGroup]:
    choices, _diagnostics = selected_packs(uow, config, pins)
    packs = uow.repo(PackRepository)
    found: dict[str, ExclusiveGroup] = {}
    for choice in sorted(choices, key=lambda item: (item.priority, item.slug)):
        for group in packs.get_version(choice.version_id).manifest.exclusive_groups:
            found[group.name] = group
    return found


def runtime_catalog(
    uow: UnitOfWork, scope_chain: Sequence[ScopeRef], config: EffectiveConfig, *, pins: PackPins | None = None
) -> RuntimeCatalogView | None:
    """Resolve installed ``runtime_catalog`` resources; returns ``None`` if none are present."""
    del scope_chain
    entries: list[RuntimeCatalogEntry] = []
    packs = uow.repo(PackRepository)
    choices, _diagnostics = selected_packs(uow, config, pins)
    rows = uow.repo(ResourceRepository).list_in_pack_versions(
        [choice.version_id for choice in choices], kind=ResourceKind.RUNTIME_CATALOG
    )
    for key in sorted({row.key for row in rows}):
        version_id = _resolved_id(uow, ResourceKind.RUNTIME_CATALOG, key, config=config, pins=pins)
        found = uow.repo(ResourceRepository).get_version(version_id, include_bodies=True)
        bodies = found.bodies or {}
        pack = packs.get_version(found.version.pack_version_id)
        entries.append(
            RuntimeCatalogEntry(
                resource_version_id=found.version.id,
                key=found.version.key,
                digest=found.version.digest,
                manifest=dict(found.version.manifest),
                body=bodies[found.version.files[0].path].decode("utf-8"),
                is_operator_snapshot=pack.origin == "runtime_catalog_snapshot",
            )
        )
    if not entries:
        return None
    return RuntimeCatalogView(tuple(entries), digest_lines(sorted(entry.digest for entry in entries)))


def pin_resource(  # noqa: PLR0913 -- explicit resource pin coordinates and actor metadata
    uow: UnitOfWork,
    *,
    scope_id: ScopeId,
    kind: ResourceKind,
    key: ResourceKey,
    version: SemVer | str,
    digest: str,
    manifest: Mapping[str, object],
    pinned_by: PrincipalId,
    pinned_at: datetime,
) -> PinnedResource:
    """Pin an extension resource by ``(scope_id, kind, key, version)`` and content ``digest``."""
    parsed_version = version if isinstance(version, SemVer) else SemVer.parse(version)
    pin_id = PinnedResourceId(
        uuid5_from_parts("planner", "pinned-resource", str(scope_id), kind.value, key, str(parsed_version))
    )
    entry = PinnedResource(
        id=pin_id,
        scope_id=scope_id,
        kind=kind,
        key=key,
        version=parsed_version,
        digest=digest,
        manifest=manifest,
        pinned_by=pinned_by,
        pinned_at=pinned_at,
    )
    return uow.repo(PinnedResourceRepository).pin(entry)


def resolve_pinned_resource(
    uow: UnitOfWork,
    *,
    scope_id: ScopeId,
    kind: ResourceKind,
    key: ResourceKey,
    version: SemVer | str | None = None,
    digest: str | None = None,
) -> PinnedResource:
    """Resolve a pinned extension resource by coordinates, failing cleanly when absent or mismatched."""
    parsed_version = (
        None if version is None else (version if isinstance(version, SemVer) else SemVer.parse(version))
    )
    found = uow.repo(PinnedResourceRepository).find(
        scope_id, kind, key, version=parsed_version, digest=digest
    )
    if found is None:
        raise NotFound(
            ErrorCode.NOT_FOUND,
            f"pinned resource {kind.value}:{key} not found",
            details={"kind": kind.value, "key": key, "scope_id": str(scope_id)},
        )
    return found


def list_pinned_resources(
    uow: UnitOfWork, *, scope_id: ScopeId, kind: ResourceKind | None = None
) -> tuple[PinnedResource, ...]:
    """List pinned resources for ``scope_id``."""
    return uow.repo(PinnedResourceRepository).list_for_scope(scope_id, kind=kind)
