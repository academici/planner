"""Built-in planner resources loader and ``planner-skills-bundle`` generator."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, cast

import planner
from planner.kernel._ai_core import contracts_module
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, NotFound, ValidationFailed
from planner.modules.extensions.domain.agent_profile import AgentProfile, parse_agent_profile
from planner.modules.extensions.domain.digest_rules import file_digest, resource_digest
from planner.modules.extensions.domain.keys import SemVer, is_digest, parse_resource_key

__all__ = [
    "BUILTIN_AGENT_PROFILE_KEYS",
    "BUILTIN_PLAN_TEMPLATE_KEYS",
    "BUILTIN_SKILL_KEYS",
    "BUILTIN_WORKFLOW_KEYS",
    "PLANNER_BUNDLE_ID",
    "PLANNER_BUNDLE_LICENSE",
    "PLANNER_BUNDLE_PUBLISHER",
    "BuiltinAgentProfile",
    "BuiltinPlanTemplate",
    "BuiltinResources",
    "BuiltinSkillResource",
    "BuiltinWorkflow",
    "PlannerSkillsBundle",
    "SkillBundleEntry",
    "SkillBundleManifest",
    "build_planner_skills_bundle",
    "builtin_resources_root",
    "load_builtin_resources",
    "verify_planner_skills_bundle",
]

BUILTIN_SKILL_KEYS: Final = ("grill-me", "to-spec", "to-tickets")
BUILTIN_PLAN_TEMPLATE_KEYS: Final = ("bugfix", "feature")
BUILTIN_AGENT_PROFILE_KEYS: Final = ("plan-auditor", "registrar")
BUILTIN_WORKFLOW_KEYS: Final = ("plan-audit", "reviewed-development")

PLANNER_BUNDLE_ID: Final = "planner-skills-bundle"
PLANNER_BUNDLE_PUBLISHER: Final = "academici/planner"
PLANNER_BUNDLE_LICENSE: Final = "MIT AND Apache-2.0"


@dataclass(frozen=True, slots=True)
class BuiltinSkillResource:
    key: str
    version: SemVer
    roles: tuple[str, ...]
    license: str
    requires: tuple[str, ...]
    manifest: Mapping[str, object]
    files: Mapping[str, bytes]
    digest: str
    skill_md_digest: str


@dataclass(frozen=True, slots=True)
class BuiltinPlanTemplate:
    key: str
    version: SemVer
    title: str
    description: str
    inputs_schema: Mapping[str, object]
    template_json: str
    manifest: Mapping[str, object]
    files: Mapping[str, bytes]
    digest: str


@dataclass(frozen=True, slots=True)
class BuiltinAgentProfile:
    key: str
    version: SemVer
    profile: AgentProfile
    manifest: Mapping[str, object]
    raw_toml: str
    digest: str


@dataclass(frozen=True, slots=True)
class BuiltinWorkflow:
    id: str
    version: SemVer
    title: str
    description: str
    manifest: Mapping[str, object]
    raw_toml: str
    digest: str


@dataclass(frozen=True, slots=True)
class SkillBundleEntry:
    """Contract-compatible skill entry in ``SkillBundleManifest`` (v1)."""

    key: str
    version: str
    path: str
    digest: str
    license: str | None = None
    roles: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillBundleEntry:
        roles_raw = data.get("roles", ())
        requires_raw = data.get("requires", ())
        return cls(
            key=str(data["key"]),
            version=str(data["version"]),
            path=str(data["path"]),
            digest=str(data["digest"]),
            license=None if data.get("license") is None else str(data["license"]),
            roles=(
                tuple(str(item) for item in cast("list[object] | tuple[object, ...]", roles_raw))
                if isinstance(roles_raw, (list, tuple))
                else ()
            ),
            requires=(
                tuple(str(item) for item in cast("list[object] | tuple[object, ...]", requires_raw))
                if isinstance(requires_raw, (list, tuple))
                else ()
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "version": self.version,
            "path": self.path,
            "digest": self.digest,
            "license": self.license or "Apache-2.0",
            "roles": list(self.roles),
            "requires": list(self.requires),
        }


@dataclass(frozen=True, slots=True)
class SkillBundleManifest:
    """Contract-compatible ``ai_core`` ``SkillBundleManifest`` (v1)."""

    schema_version: Literal["v1"]
    bundle_id: str
    bundle_version: str
    publisher: str
    license: str
    archive_digest: str
    skills: tuple[SkillBundleEntry, ...]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillBundleManifest:
        if data.get("schema_version") != "v1":
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "skill bundle manifest schema_version must be 'v1'",
                details={"schema_version": str(data.get("schema_version"))},
            )
        skills_raw = data.get("skills")
        if not isinstance(skills_raw, (list, tuple)):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "skill bundle manifest skills must be a list")
        bundle_id = str(data.get("bundle_id", ""))
        bundle_version = str(data.get("bundle_version", ""))
        publisher = str(data.get("publisher", ""))
        license_id = str(data.get("license", ""))
        archive_digest = str(data.get("archive_digest", ""))
        if not bundle_id or not publisher or not license_id:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "skill bundle metadata fields must be non-empty")
        SemVer.parse(bundle_version)
        if not is_digest(archive_digest):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid archive_digest in bundle manifest")
        parsed_entries: list[SkillBundleEntry] = []
        for raw_entry in cast("list[object] | tuple[object, ...]", skills_raw):
            if not isinstance(raw_entry, Mapping):
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "skill entry must be an object")
            entry = SkillBundleEntry.from_dict(cast("Mapping[str, Any]", raw_entry))
            parse_resource_key(entry.key, prompt_block=False)
            SemVer.parse(entry.version)
            if not is_digest(entry.digest):
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"invalid digest for skill entry {entry.key}",
                )
            parsed_entries.append(entry)
        return cls(
            schema_version="v1",
            bundle_id=bundle_id,
            bundle_version=bundle_version,
            publisher=publisher,
            license=license_id,
            archive_digest=archive_digest,
            skills=tuple(parsed_entries),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "bundle_id": self.bundle_id,
            "bundle_version": self.bundle_version,
            "publisher": self.publisher,
            "license": self.license,
            "archive_digest": self.archive_digest,
            "skills": [entry.to_dict() for entry in self.skills],
        }


def _validate_bundle_contract(manifest_dict: Mapping[str, Any]) -> SkillBundleManifest:
    """Validate via ``ai_core.contracts`` when available, plus strict offline checks."""
    contracts = contracts_module()
    if contracts is not None:
        validate_fn = getattr(contracts, "validate_contract", None)
        if callable(validate_fn):
            validate_fn("skill_bundle_manifest.schema.json", dict(manifest_dict))
    return SkillBundleManifest.from_dict(manifest_dict)


@dataclass(frozen=True, slots=True)
class BuiltinResources:
    skills: Mapping[str, BuiltinSkillResource]
    plan_templates: Mapping[str, BuiltinPlanTemplate]
    agent_profiles: Mapping[str, BuiltinAgentProfile]
    workflows: Mapping[str, BuiltinWorkflow]

    def skill(self, key: str) -> BuiltinSkillResource:
        found = self.skills.get(key)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "builtin skill not found",
                details={"kind": "skill", "key": key},
            )
        return found

    def plan_template(self, key: str) -> BuiltinPlanTemplate:
        found = self.plan_templates.get(key)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "builtin plan template not found",
                details={"kind": "plan_template", "key": key},
            )
        return found

    def agent_profile(self, key: str) -> BuiltinAgentProfile:
        found = self.agent_profiles.get(key)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "builtin agent profile not found",
                details={"kind": "agent_profile", "key": key},
            )
        return found

    def workflow(self, key: str) -> BuiltinWorkflow:
        found = self.workflows.get(key)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "builtin workflow not found",
                details={"kind": "workflow", "key": key},
            )
        return found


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


def _load_skills(root: Traversable) -> dict[str, BuiltinSkillResource]:
    skills_dir = root / "skills"
    loaded: dict[str, BuiltinSkillResource] = {}
    for key in BUILTIN_SKILL_KEYS:
        skill_dir = skills_dir / key
        if not skill_dir.is_dir():
            raise RuntimeError(f"missing builtin skill directory: {key}")
        files = _collect_files(skill_dir)
        if "manifest.toml" not in files or "SKILL.md" not in files:
            raise RuntimeError(f"builtin skill {key} requires manifest.toml and SKILL.md")
        manifest = tomllib.loads(files["manifest.toml"].decode("utf-8"))
        parse_resource_key(str(manifest["key"]), prompt_block=False)
        if manifest["key"] != key:
            raise RuntimeError(f"builtin skill {key} manifest key mismatch: {manifest['key']!r}")
        version = SemVer.parse(str(manifest["version"]))
        roles = tuple(str(r) for r in cast("list[object]", manifest.get("roles", [])))
        requires = tuple(str(r) for r in cast("list[object]", manifest.get("requires", [])))
        license_id = str(manifest["license"])
        loaded[key] = BuiltinSkillResource(
            key=key,
            version=version,
            roles=roles,
            license=license_id,
            requires=requires,
            manifest=MappingProxyType(manifest),
            files=MappingProxyType(files),
            digest=resource_digest(files),
            skill_md_digest=file_digest(files["SKILL.md"]),
        )
    return loaded


def _load_plan_templates(root: Traversable) -> dict[str, BuiltinPlanTemplate]:
    templates_dir = root / "plan-templates"
    loaded: dict[str, BuiltinPlanTemplate] = {}
    for key in BUILTIN_PLAN_TEMPLATE_KEYS:
        tmpl_dir = templates_dir / key
        if not tmpl_dir.is_dir():
            raise RuntimeError(f"missing builtin plan template directory: {key}")
        files = _collect_files(tmpl_dir)
        if "manifest.toml" not in files or "template.json" not in files:
            raise RuntimeError(f"builtin plan template {key} requires manifest.toml and template.json")
        manifest = tomllib.loads(files["manifest.toml"].decode("utf-8"))
        if manifest.get("key") != key:
            raise RuntimeError(f"builtin plan template {key} manifest key mismatch")
        version = SemVer.parse(str(manifest["version"]))
        template_text = files["template.json"].decode("utf-8")
        json.loads(template_text)
        inputs_schema = cast("Mapping[str, object]", manifest["inputs_schema"])
        loaded[key] = BuiltinPlanTemplate(
            key=key,
            version=version,
            title=str(manifest["title"]),
            description=str(manifest["description"]),
            inputs_schema=MappingProxyType(dict(inputs_schema)),
            template_json=template_text,
            manifest=MappingProxyType(manifest),
            files=MappingProxyType(files),
            digest=resource_digest(files),
        )
    return loaded


def _load_agent_profiles(root: Traversable) -> dict[str, BuiltinAgentProfile]:
    profiles_dir = root / "agent-profiles"
    loaded: dict[str, BuiltinAgentProfile] = {}
    for key in BUILTIN_AGENT_PROFILE_KEYS:
        node = profiles_dir / f"{key}.toml"
        if not node.is_file():
            raise RuntimeError(f"missing builtin agent profile: {key}.toml")
        raw_bytes = node.read_bytes()
        raw_toml = raw_bytes.decode("utf-8")
        doc = tomllib.loads(raw_toml)
        profile = parse_agent_profile(doc)
        if profile.key != key:
            raise RuntimeError(f"builtin agent profile {key} key mismatch: {profile.key!r}")
        loaded[key] = BuiltinAgentProfile(
            key=key,
            version=profile.version,
            profile=profile,
            manifest=MappingProxyType(doc),
            raw_toml=raw_toml,
            digest=resource_digest({f"{key}.toml": raw_bytes}),
        )
    return loaded


def _load_workflows(root: Traversable) -> dict[str, BuiltinWorkflow]:
    workflows_dir = root / "workflows"
    loaded: dict[str, BuiltinWorkflow] = {}
    for key in BUILTIN_WORKFLOW_KEYS:
        node = workflows_dir / f"{key}.toml"
        if not node.is_file():
            raise RuntimeError(f"missing builtin workflow: {key}.toml")
        raw_bytes = node.read_bytes()
        raw_toml = raw_bytes.decode("utf-8")
        doc = tomllib.loads(raw_toml)
        if doc.get("id") != key:
            raise RuntimeError(f"builtin workflow {key} id mismatch: {doc.get('id')!r}")
        version = SemVer.parse(str(doc["version"]))
        stages = doc.get("stage")
        if not isinstance(stages, list) or not stages:
            raise RuntimeError(f"builtin workflow {key} has no stages")
        loaded[key] = BuiltinWorkflow(
            id=key,
            version=version,
            title=str(doc["title"]),
            description=str(doc["description"]),
            manifest=MappingProxyType(doc),
            raw_toml=raw_toml,
            digest=resource_digest({f"{key}.toml": raw_bytes}),
        )
    return loaded


def load_builtin_resources(root: Traversable | None = None) -> BuiltinResources:
    """Load and validate all built-in planner skills, templates, profiles, and workflows."""
    resolved_root = builtin_resources_root() if root is None else root
    return BuiltinResources(
        skills=MappingProxyType(_load_skills(resolved_root)),
        plan_templates=MappingProxyType(_load_plan_templates(resolved_root)),
        agent_profiles=MappingProxyType(_load_agent_profiles(resolved_root)),
        workflows=MappingProxyType(_load_workflows(resolved_root)),
    )


def _deterministic_tar_gz(entries: Mapping[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        for arcname in sorted(entries):
            data = entries[arcname]
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def build_planner_skills_bundle(
    output_dir: Path | None = None,
    *,
    bundle_version: str = "0.1.0",
    publisher: str = PLANNER_BUNDLE_PUBLISHER,
    license_id: str = PLANNER_BUNDLE_LICENSE,
    root: Traversable | None = None,
) -> PlannerSkillsBundle:
    """Build deterministic ``planner-skills-bundle`` archive and ``SkillBundleManifest``."""
    SemVer.parse(bundle_version)
    builtins = load_builtin_resources(root)

    archive_files: dict[str, bytes] = {}
    skill_entries: list[SkillBundleEntry] = []
    for key in sorted(builtins.skills):
        skill = builtins.skills[key]
        for rel_path, body in skill.files.items():
            archive_files[f"skills/{key}/{rel_path}"] = body
        skill_entries.append(
            SkillBundleEntry(
                key=skill.key,
                version=str(skill.version),
                path=f"skills/{key}/SKILL.md",
                digest=skill.skill_md_digest,
                license=skill.license,
                roles=skill.roles,
                requires=skill.requires,
            )
        )

    archive_bytes = _deterministic_tar_gz(archive_files)
    archive_digest = file_digest(archive_bytes)
    manifest = SkillBundleManifest(
        schema_version="v1",
        bundle_id=PLANNER_BUNDLE_ID,
        bundle_version=bundle_version,
        publisher=publisher,
        license=license_id,
        archive_digest=archive_digest,
        skills=tuple(skill_entries),
    )
    _validate_bundle_contract(manifest.to_dict())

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


def verify_planner_skills_bundle(
    archive_bytes: bytes, manifest: SkillBundleManifest | Mapping[str, Any]
) -> SkillBundleManifest:
    """Verify archive digest, ``SkillBundleManifest`` contract, and every skill entry digest."""
    manifest_dict = manifest.to_dict() if isinstance(manifest, SkillBundleManifest) else dict(manifest)
    parsed = _validate_bundle_contract(manifest_dict)
    actual_archive_digest = file_digest(archive_bytes)
    if actual_archive_digest != parsed.archive_digest:
        raise Conflict(
            ErrorCode.EXTENSION_DIGEST_CONFLICT,
            "planner-skills-bundle archive digest mismatch",
            details={
                "expected": parsed.archive_digest,
                "actual": actual_archive_digest,
            },
        )
    archive_members: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            if extracted is not None:
                archive_members[member.name] = extracted.read()
    for entry in parsed.skills:
        content = archive_members.get(entry.path)
        if content is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                f"bundle skill path {entry.path!r} missing from archive",
                details={"kind": "skill", "key": entry.key, "path": entry.path},
            )
        actual_digest = file_digest(content)
        if actual_digest != entry.digest:
            raise Conflict(
                ErrorCode.EXTENSION_DIGEST_CONFLICT,
                f"skill {entry.key} digest mismatch in bundle archive",
                details={
                    "key": entry.key,
                    "expected": entry.digest,
                    "actual": actual_digest,
                },
            )
    return parsed
