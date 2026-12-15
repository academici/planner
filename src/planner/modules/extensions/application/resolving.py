"""Reads of resolved extension resources and pinned entries in the caller's transaction."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, cast

from planner.kernel.ids import ResourceVersionId
from planner.kernel.outcomes import Diagnostic
from planner.modules.extensions.application.bundle import (
    builtin_resources_root,
    load_builtin_resources,
)
from planner.modules.extensions.domain.bundle import BuiltinResources
from planner.modules.extensions.domain.digest_rules import file_digest
from planner.modules.extensions.domain.keys import VersionConstraint, uuid5_from_parts
from planner.modules.extensions.domain.kinds import ResourceKind
from planner.modules.extensions.domain.pack import CORE_PACK
from planner.modules.extensions.domain.resolution import (
    PackChoice,
    ResolutionDecision,
    ResolutionOutcome,
    choices_from_pins,
    choose_pack_versions,
    parse_resource_pin,
    require_chosen,
    resolve,
)
from planner.modules.extensions.generated.views import (
    ResourceKind as ViewKind,
)
from planner.modules.extensions.generated.views import (
    ResourceVersionView,
    ResourceVersionViewFilesItem,
)
from planner.modules.extensions.ports import PackRepository, QuarantineRepository, ResourceRepository

if TYPE_CHECKING:
    from collections.abc import Mapping

    from planner.kernel.ports_uow import UnitOfWork
    from planner.modules.extensions.domain.pack import PackPins
    from planner.modules.extensions.domain.resource import ResourceVersionWithBodies
    from planner.platform.config import EffectiveConfig

__all__ = [
    "active_decision",
    "builtin_resource_view",
    "chosen_pack_versions",
    "decide",
    "resolved_keys",
    "resource_version_view",
    "selected_packs",
    "version_view",
]

_BUILTIN_PACK_VERSION_ID = uuid5_from_parts("planner", "builtin-pack-version", "core", "0.1.0")


def _priorities(config: EffectiveConfig) -> Mapping[str, int]:
    return cast("Mapping[str, int]", config.get("extensions.packs.priority"))


def selected_packs(
    uow: UnitOfWork, config: EffectiveConfig, pins: PackPins | None
) -> tuple[tuple[PackChoice, ...], tuple[Diagnostic, ...]]:
    installed = uow.repo(PackRepository).list_versions()
    if pins is not None:
        return choices_from_pins(pins, installed, priorities=_priorities(config)), ()
    enabled = cast("list[str]", config.get("extensions.packs.enabled"))
    versions = cast("Mapping[str, str]", config.get("extensions.packs.versions"))
    return choose_pack_versions(
        [CORE_PACK, *enabled],
        {slug: VersionConstraint.parse(text) for slug, text in versions.items()},
        installed,
        priorities=_priorities(config),
    )


def chosen_pack_versions(
    uow: UnitOfWork, config: EffectiveConfig
) -> tuple[tuple[PackChoice, ...], tuple[str, ...]]:
    """Return the pack snapshot for a run and any packs missing a fitting version."""
    choices, diagnostics = selected_packs(uow, config, None)
    return choices, tuple(item.target or "" for item in diagnostics)


def decide(
    uow: UnitOfWork, kind: ResourceKind, key: str, *, config: EffectiveConfig, pins: PackPins | None
) -> tuple[ResolutionDecision, tuple[Diagnostic, ...], tuple[str, ...]]:
    choices, diagnostics = selected_packs(uow, config, pins)
    versions = uow.repo(ResourceRepository).versions_of(kind, key, [choice.version_id for choice in choices])
    quarantine = uow.repo(QuarantineRepository).quarantined_ids([row.id for row in versions])
    pinned = cast("Mapping[str, str]", config.get("extensions.resources.pinned")).get(f"{kind.value}:{key}")
    pin = None if pinned is None else parse_resource_pin(pinned)
    decision = resolve(kind, key, choices, versions, quarantine, pin)
    return decision, diagnostics, tuple(item.target or "" for item in diagnostics)


def _builtin_keys_for_kind(kind: ResourceKind, builtins: BuiltinResources) -> tuple[str, ...]:
    if kind is ResourceKind.SKILL:
        return tuple(builtins.skills)
    if kind is ResourceKind.PLAN_TEMPLATE:
        return tuple(builtins.plan_templates)
    if kind is ResourceKind.AGENT_PROFILE:
        return tuple(builtins.agent_profiles)
    if kind is ResourceKind.WORKFLOW:
        return tuple(builtins.workflows)
    return ()


def builtin_resource_view(
    kind: ResourceKind, key: str, *, include_bodies: bool = False
) -> ResourceVersionView | None:
    """Resolve a built-in planner resource directly from package data when not overridden in storage."""
    builtins = load_builtin_resources(builtin_resources_root())
    if kind is ResourceKind.SKILL and key in builtins.skills:
        skill = builtins.skills[key]
        return ResourceVersionView(
            resource_version_id=ResourceVersionId(uuid5_from_parts("planner", "builtin", kind.value, key)),
            kind=ViewKind(kind.value),
            key=key,
            version=str(skill.version),
            digest=skill.digest,
            pack_version_id=_BUILTIN_PACK_VERSION_ID,
            manifest=dict(skill.manifest),
            files=tuple(
                ResourceVersionViewFilesItem(path=path, size_bytes=len(body), digest=file_digest(body))
                for path, body in sorted(skill.files.items())
            ),
            bodies={path: _body_text(body) for path, body in sorted(skill.files.items())}
            if include_bodies
            else None,
        )
    if kind is ResourceKind.PLAN_TEMPLATE and key in builtins.plan_templates:
        tmpl = builtins.plan_templates[key]
        return ResourceVersionView(
            resource_version_id=ResourceVersionId(uuid5_from_parts("planner", "builtin", kind.value, key)),
            kind=ViewKind(kind.value),
            key=key,
            version=str(tmpl.version),
            digest=tmpl.digest,
            pack_version_id=_BUILTIN_PACK_VERSION_ID,
            manifest=dict(tmpl.manifest),
            files=tuple(
                ResourceVersionViewFilesItem(path=path, size_bytes=len(body), digest=file_digest(body))
                for path, body in sorted(tmpl.files.items())
            ),
            bodies={path: _body_text(body) for path, body in sorted(tmpl.files.items())}
            if include_bodies
            else None,
        )
    if kind is ResourceKind.AGENT_PROFILE and key in builtins.agent_profiles:
        profile = builtins.agent_profiles[key]
        body = profile.raw_toml.encode("utf-8")
        path = f"agent-profiles/{key}.toml"
        return ResourceVersionView(
            resource_version_id=ResourceVersionId(uuid5_from_parts("planner", "builtin", kind.value, key)),
            kind=ViewKind(kind.value),
            key=key,
            version=str(profile.version),
            digest=profile.digest,
            pack_version_id=_BUILTIN_PACK_VERSION_ID,
            manifest=dict(profile.manifest),
            files=(ResourceVersionViewFilesItem(path=path, size_bytes=len(body), digest=file_digest(body)),),
            bodies={path: _body_text(body)} if include_bodies else None,
        )
    if kind is ResourceKind.WORKFLOW and key in builtins.workflows:
        wf = builtins.workflows[key]
        body = wf.raw_toml.encode("utf-8")
        path = f"workflows/{key}.toml"
        return ResourceVersionView(
            resource_version_id=ResourceVersionId(uuid5_from_parts("planner", "builtin", kind.value, key)),
            kind=ViewKind(kind.value),
            key=key,
            version=str(wf.version),
            digest=wf.digest,
            pack_version_id=_BUILTIN_PACK_VERSION_ID,
            manifest=dict(wf.manifest),
            files=(ResourceVersionViewFilesItem(path=path, size_bytes=len(body), digest=file_digest(body)),),
            bodies={path: _body_text(body)} if include_bodies else None,
        )
    return None


def resolved_keys(
    uow: UnitOfWork, kind: ResourceKind, *, config: EffectiveConfig, pins: PackPins | None
) -> tuple[str, ...]:
    """Return sorted resource keys available in selected pack versions plus built-ins."""
    choices, _diagnostics = selected_packs(uow, config, pins)
    rows = uow.repo(ResourceRepository).list_in_pack_versions(
        [choice.version_id for choice in choices], kind=kind
    )
    keys = {row.key for row in rows}
    builtins = load_builtin_resources(builtin_resources_root())
    keys.update(_builtin_keys_for_kind(kind, builtins))
    return tuple(sorted(keys))


def active_decision(
    uow: UnitOfWork, kind: ResourceKind, key: str, *, config: EffectiveConfig, pins: PackPins | None
) -> ResourceVersionId | None:
    """Return chosen resource version id, or ``None`` if all stored candidates are quarantined."""
    decision, _diagnostics, missing = decide(uow, kind, key, config=config, pins=pins)
    if decision.outcome is ResolutionOutcome.QUARANTINED:
        return None
    if decision.chosen is None and not decision.candidates:
        builtin = builtin_resource_view(kind, key)
        if builtin is not None:
            return ResourceVersionId(builtin.resource_version_id)
    return require_chosen(decision, missing_packs=missing).id


def _body_text(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return base64.b64encode(content).decode("ascii")


def version_view(found: ResourceVersionWithBodies) -> ResourceVersionView:
    version = found.version
    return ResourceVersionView(
        resource_version_id=version.id,
        kind=ViewKind(version.kind.value),
        key=version.key,
        version=str(version.version),
        digest=version.digest,
        pack_version_id=version.pack_version_id,
        manifest=dict(version.manifest),
        files=tuple(
            ResourceVersionViewFilesItem(path=item.path, size_bytes=item.size_bytes, digest=item.digest)
            for item in version.files
        ),
        bodies=None
        if found.bodies is None
        else {path: _body_text(body) for path, body in found.bodies.items()},
    )


def resource_version_view(
    uow: UnitOfWork, version_id: ResourceVersionId, *, include_bodies: bool = False
) -> ResourceVersionView:
    builtins = load_builtin_resources(builtin_resources_root())
    for kind in (
        ResourceKind.SKILL,
        ResourceKind.PLAN_TEMPLATE,
        ResourceKind.AGENT_PROFILE,
        ResourceKind.WORKFLOW,
    ):
        for key in _builtin_keys_for_kind(kind, builtins):
            if uuid5_from_parts("planner", "builtin", kind.value, key) == version_id:
                view = builtin_resource_view(kind, key, include_bodies=include_bodies)
                if view is not None:
                    return view
    return version_view(uow.repo(ResourceRepository).get_version(version_id, include_bodies=include_bodies))
