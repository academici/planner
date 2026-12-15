"""Application-layer loader and filesystem exporter for built-in planner resources."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

import planner
from planner.modules.extensions.domain.bundle import (
    BUILTIN_AGENT_PROFILE_KEYS,
    BUILTIN_PLAN_TEMPLATE_KEYS,
    BUILTIN_SKILL_KEYS,
    BUILTIN_WORKFLOW_KEYS,
    PLANNER_BUNDLE_ID,
    PLANNER_BUNDLE_LICENSE,
    PLANNER_BUNDLE_PUBLISHER,
    BuiltinResources,
    SkillBundleManifest,
    build_skills_bundle_payload,
    parse_builtin_resources,
)

__all__ = [
    "PlannerSkillsBundle",
    "build_planner_skills_bundle",
    "builtin_resources_root",
    "load_builtin_resources",
]


@dataclass(frozen=True, slots=True)
class PlannerSkillsBundle:
    manifest: SkillBundleManifest
    archive_bytes: bytes
    archive_path: Path | None = None
    manifest_path: Path | None = None


def builtin_resources_root() -> Traversable:
    """Return the packaged ``planner/resources`` directory without reading cwd or env."""
    packaged = resources.files("planner") / "resources"
    if packaged.is_dir():
        return packaged
    package_file = getattr(planner, "__file__", None)
    if package_file is not None:
        for parent in Path(package_file).resolve().parents:
            candidate = parent / "src" / "planner" / "resources"
            if candidate.is_dir():
                return candidate
    raise RuntimeError("planner builtin resources not found")


def _collect_files(directory: Traversable, prefix: str = "") -> dict[str, bytes]:
    collected: dict[str, bytes] = {}
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        rel = f"{prefix}/{entry.name}" if prefix else entry.name
        if entry.is_dir():
            collected.update(_collect_files(entry, rel))
        elif entry.is_file():
            collected[rel] = entry.read_bytes()
    return collected


def load_builtin_resources(root: Traversable | None = None) -> BuiltinResources:
    """Load and validate all built-in planner skills, templates, profiles, and workflows."""
    resolved_root = builtin_resources_root() if root is None else root

    skills_dir = resolved_root / "skills"
    skill_files: dict[str, dict[str, bytes]] = {}
    for key in BUILTIN_SKILL_KEYS:
        skill_dir = skills_dir / key
        if not skill_dir.is_dir():
            raise RuntimeError(f"missing builtin skill directory: {key}")
        skill_files[key] = _collect_files(skill_dir)

    templates_dir = resolved_root / "plan-templates"
    template_files: dict[str, dict[str, bytes]] = {}
    for key in BUILTIN_PLAN_TEMPLATE_KEYS:
        tmpl_dir = templates_dir / key
        if not tmpl_dir.is_dir():
            raise RuntimeError(f"missing builtin plan template directory: {key}")
        template_files[key] = _collect_files(tmpl_dir)

    profiles_dir = resolved_root / "agent-profiles"
    profile_files: dict[str, bytes] = {}
    for key in BUILTIN_AGENT_PROFILE_KEYS:
        node = profiles_dir / f"{key}.toml"
        if not node.is_file():
            raise RuntimeError(f"missing builtin agent profile: {key}.toml")
        profile_files[key] = node.read_bytes()

    workflows_dir = resolved_root / "workflows"
    workflow_files: dict[str, bytes] = {}
    for key in BUILTIN_WORKFLOW_KEYS:
        node = workflows_dir / f"{key}.toml"
        if not node.is_file():
            raise RuntimeError(f"missing builtin workflow: {key}.toml")
        workflow_files[key] = node.read_bytes()

    return parse_builtin_resources(
        skill_files=skill_files,
        template_files=template_files,
        profile_files=profile_files,
        workflow_files=workflow_files,
    )


def build_planner_skills_bundle(
    output_dir: Path | None = None,
    *,
    bundle_version: str = "0.1.0",
    publisher: str = PLANNER_BUNDLE_PUBLISHER,
    license_id: str = PLANNER_BUNDLE_LICENSE,
    root: Traversable | None = None,
) -> PlannerSkillsBundle:
    """Build deterministic ``planner-skills-bundle`` archive and ``SkillBundleManifest``."""
    builtins = load_builtin_resources(root)
    manifest, archive_bytes = build_skills_bundle_payload(
        builtins,
        bundle_version=bundle_version,
        publisher=publisher,
        license_id=license_id,
    )

    archive_path: Path | None = None
    manifest_path: Path | None = None
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        archive_path = output_dir / f"{PLANNER_BUNDLE_ID}-{bundle_version}.tar.gz"
        manifest_path = output_dir / f"{PLANNER_BUNDLE_ID}-{bundle_version}.manifest.json"
        archive_path.write_bytes(archive_bytes)
        manifest_path.write_text(
            json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    return PlannerSkillsBundle(
        manifest=manifest,
        archive_bytes=archive_bytes,
        archive_path=archive_path,
        manifest_path=manifest_path,
    )
