"""Pure built-in planner resources parsing and ``planner-skills-bundle`` builder/verifier."""

from __future__ import annotations

import gzip
import io
import json
import re
import tarfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal, cast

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
    "SkillBundleEntry",
    "SkillBundleManifest",
    "build_skills_bundle_payload",
    "parse_builtin_resources",
    "verify_planner_skills_bundle",
]

BUILTIN_SKILL_KEYS: Final = ("grill-me", "research", "to-spec", "to-tickets")
BUILTIN_PLAN_TEMPLATE_KEYS: Final = ("bugfix", "feature")
BUILTIN_AGENT_PROFILE_KEYS: Final = ("plan-auditor", "registrar")
BUILTIN_WORKFLOW_KEYS: Final = ("plan-audit", "reviewed-development")

PLANNER_BUNDLE_ID: Final = "planner-skills-bundle"
PLANNER_BUNDLE_PUBLISHER: Final = "academici/planner"
PLANNER_BUNDLE_LICENSE: Final = "MIT AND Apache-2.0"

_BUNDLE_ID_RE: Final = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
_SKILL_KEY_RE: Final = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")
_SAFE_RELATIVE_PATH_RE: Final = re.compile(
    r"\A(?:[A-Za-z0-9_-][A-Za-z0-9._-]*|\.[A-Za-z0-9_-][A-Za-z0-9._-]*|\.\.[A-Za-z0-9._-]+)"
    r"(?:/(?:[A-Za-z0-9_-][A-Za-z0-9._-]*|\.[A-Za-z0-9_-][A-Za-z0-9._-]*|\.\.[A-Za-z0-9._-]+))*\Z"
)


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


def _validate_safe_relative_path(path: object, *, field: str) -> str:
    if (
        not isinstance(path, str)
        or not (1 <= len(path) <= 256)
        or "\n" in path
        or _SAFE_RELATIVE_PATH_RE.fullmatch(path) is None
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"invalid SafeRelativePath for {field}",
            details={"field": field, "path": str(path)},
        )
    return path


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
        key = data.get("key")
        if not isinstance(key, str) or "\n" in key or _SKILL_KEY_RE.fullmatch(key) is None:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid skill key in bundle entry")
        parse_resource_key(key, prompt_block=False)
        version = data.get("version")
        if not isinstance(version, str):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "skill entry version must be a string")
        SemVer.parse(version)
        path = _validate_safe_relative_path(data.get("path"), field=f"skills[{key}].path")
        digest = data.get("digest")
        if not is_digest(digest):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"invalid digest for skill entry {key}",
            )
        raw_license = data.get("license")
        if raw_license is not None and (
            not isinstance(raw_license, str) or not (1 <= len(raw_license) <= 128)
        ):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"invalid license for skill entry {key}",
            )
        roles_raw = data.get("roles", ())
        requires_raw = data.get("requires", ())
        if not isinstance(roles_raw, (list, tuple)) or not isinstance(requires_raw, (list, tuple)):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"roles and requires must be arrays for skill entry {key}",
            )
        roles = tuple(str(item) for item in cast("list[object] | tuple[object, ...]", roles_raw))
        requires = tuple(str(item) for item in cast("list[object] | tuple[object, ...]", requires_raw))
        for role in roles:
            if not (1 <= len(role) <= 64):
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"invalid role in skill entry {key}")
        for req in requires:
            if "\n" in req or _SKILL_KEY_RE.fullmatch(req) is None:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"invalid requires key in skill entry {key}")
        return cls(
            key=key,
            version=version,
            path=path,
            digest=cast("str", digest),
            license=raw_license,
            roles=roles,
            requires=requires,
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
        if not isinstance(skills_raw, (list, tuple)) or not skills_raw:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "skill bundle manifest skills must be a non-empty list",
            )
        bundle_id = data.get("bundle_id")
        bundle_version = data.get("bundle_version")
        publisher = data.get("publisher")
        license_id = data.get("license")
        archive_digest = data.get("archive_digest")
        if not isinstance(bundle_id, str) or "\n" in bundle_id or _BUNDLE_ID_RE.fullmatch(bundle_id) is None:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid bundle_id in bundle manifest")
        if (
            not isinstance(publisher, str)
            or not (1 <= len(publisher) <= 128)
            or not isinstance(license_id, str)
            or not (1 <= len(license_id) <= 128)
        ):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "skill bundle metadata fields must be valid")
        if not isinstance(bundle_version, str):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "bundle_version must be a string")
        SemVer.parse(bundle_version)
        if not is_digest(archive_digest):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid archive_digest in bundle manifest")
        parsed_entries: list[SkillBundleEntry] = []
        for raw_entry in cast("list[object] | tuple[object, ...]", skills_raw):
            if not isinstance(raw_entry, Mapping):
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "skill entry must be an object")
            parsed_entries.append(SkillBundleEntry.from_dict(cast("Mapping[str, Any]", raw_entry)))
        return cls(
            schema_version="v1",
            bundle_id=bundle_id,
            bundle_version=bundle_version,
            publisher=publisher,
            license=license_id,
            archive_digest=cast("str", archive_digest),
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
            try:
                validate_fn("skill_bundle_manifest.schema.json", dict(manifest_dict))
            except Exception as exc:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"skill bundle manifest failed ai_core schema validation: {exc}",
                ) from exc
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


def _parse_skills(skill_files: Mapping[str, Mapping[str, bytes]]) -> dict[str, BuiltinSkillResource]:
    loaded: dict[str, BuiltinSkillResource] = {}
    for key in BUILTIN_SKILL_KEYS:
        files = skill_files.get(key)
        if files is None:
            raise RuntimeError(f"missing builtin skill directory: {key}")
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
            files=MappingProxyType(dict(sorted(files.items()))),
            digest=resource_digest(files),
            skill_md_digest=file_digest(files["SKILL.md"]),
        )
    return loaded


def _parse_plan_templates(
    template_files: Mapping[str, Mapping[str, bytes]],
) -> dict[str, BuiltinPlanTemplate]:
    loaded: dict[str, BuiltinPlanTemplate] = {}
    for key in BUILTIN_PLAN_TEMPLATE_KEYS:
        files = template_files.get(key)
        if files is None:
            raise RuntimeError(f"missing builtin plan template directory: {key}")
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
            files=MappingProxyType(dict(sorted(files.items()))),
            digest=resource_digest(files),
        )
    return loaded


def _parse_agent_profiles(profile_files: Mapping[str, bytes]) -> dict[str, BuiltinAgentProfile]:
    loaded: dict[str, BuiltinAgentProfile] = {}
    for key in BUILTIN_AGENT_PROFILE_KEYS:
        raw_bytes = profile_files.get(key)
        if raw_bytes is None:
            raise RuntimeError(f"missing builtin agent profile: {key}.toml")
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


def _parse_workflows(workflow_files: Mapping[str, bytes]) -> dict[str, BuiltinWorkflow]:
    loaded: dict[str, BuiltinWorkflow] = {}
    for key in BUILTIN_WORKFLOW_KEYS:
        raw_bytes = workflow_files.get(key)
        if raw_bytes is None:
            raise RuntimeError(f"missing builtin workflow: {key}.toml")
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


def parse_builtin_resources(
    *,
    skill_files: Mapping[str, Mapping[str, bytes]],
    template_files: Mapping[str, Mapping[str, bytes]],
    profile_files: Mapping[str, bytes],
    workflow_files: Mapping[str, bytes],
) -> BuiltinResources:
    """Validate and assemble ``BuiltinResources`` from in-memory file byte mappings."""
    return BuiltinResources(
        skills=MappingProxyType(_parse_skills(skill_files)),
        plan_templates=MappingProxyType(_parse_plan_templates(template_files)),
        agent_profiles=MappingProxyType(_parse_agent_profiles(profile_files)),
        workflows=MappingProxyType(_parse_workflows(workflow_files)),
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


def build_skills_bundle_payload(
    builtins: BuiltinResources,
    *,
    bundle_version: str = "0.1.0",
    publisher: str = PLANNER_BUNDLE_PUBLISHER,
    license_id: str = PLANNER_BUNDLE_LICENSE,
) -> tuple[SkillBundleManifest, bytes]:
    """Build deterministic ``planner-skills-bundle`` manifest and tar.gz bytes in memory."""
    SemVer.parse(bundle_version)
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
    return manifest, archive_bytes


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
