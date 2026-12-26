#!/usr/bin/env python3
"""Offline release artifact verifier for the 4-product split (D-01, D-02, D-03).

Verifies:
- Prefixed distribution names (``academici-{ai-core,orch,planner,skills}``) in ``SHA256SUMS``,
  wheel filenames, wheel ``METADATA`` ``Name``/``Requires-Dist`` headers, and install specs
  (D-01 Dependency Confusion defense).
- ``SHA256SUMS`` integrity across wheels, standalone ``orch`` binaries, and data-only skill bundles.
- Platform/ABI3 tags (Linux x86-64, ``cp312-abi3`` for ``academici-orch``) and licenses (D-02, D-03).
- Offline installation via ``--no-index --find-links`` without PyPI access or a Rust compiler.
- Standalone ``SkillBundleManifest`` v1 archives (``planner-skills-bundle``, ``orch-skills-bundle``).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email.parser import Parser as EmailParser
from pathlib import Path, PurePosixPath
from typing import Final, Literal, cast

PRODUCT_DISTRIBUTIONS: Final[Mapping[str, str]] = {
    "ai-core": "academici-ai-core",
    "orch": "academici-orch",
    "planner": "academici-planner",
    "skills": "academici-skills",
}
DISTRIBUTION_TO_PRODUCT: Final[Mapping[str, str]] = {v: k for k, v in PRODUCT_DISTRIBUTIONS.items()}
FORBIDDEN_UNPREFIXED_DISTRIBUTIONS: Final[frozenset[str]] = frozenset(PRODUCT_DISTRIBUTIONS.keys())
EXPECTED_LICENSES: Final[Mapping[str, frozenset[str]]] = {
    "ai-core": frozenset({"MIT OR Apache-2.0"}),
    "orch": frozenset({"MIT OR Apache-2.0"}),
    "planner": frozenset({"MIT"}),
    "skills": frozenset({"MIT"}),
}

ORCH_PROTOCOL_MIN_VERSION: Final[tuple[int, int, int]] = (0, 1, 0)
ORCH_PROTOCOL_MAX_EXCLUSIVE: Final[tuple[int, int, int]] = (0, 2, 0)

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}$")
_SEMVER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:orch\s+)?v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:[-+][A-Za-z0-9._-]+)?$"
)
_WHEEL_RE: Final[re.Pattern[str]] = re.compile(
    r"^([A-Za-z0-9._]+)-([0-9][A-Za-z0-9._+]*)(?:-[0-9][A-Za-z0-9_]*)?"
    r"-([A-Za-z0-9._]+)-([A-Za-z0-9._]+)-([A-Za-z0-9._]+)\.whl$"
)
_REQ_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_SKILL_BUNDLE_ARCHIVE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(planner-skills-bundle|orch-skills-bundle)-([0-9]+\.[0-9]+\.[0-9]+)\.(?:tar|tar\.gz)$"
)
_SKILL_BUNDLE_MANIFEST_RE: Final[re.Pattern[str]] = re.compile(
    r"^(planner-skills-bundle|orch-skills-bundle)-([0-9]+\.[0-9]+\.[0-9]+)\.manifest\.json$"
)
_SAFE_REL_PART_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]+$")
_LINUX_X86_64_PLATFORM_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:linux_x86_64|manylinux(?:1|2010|2014)?_x86_64|"
    r"manylinux_[0-9]+_[0-9]+_x86_64|musllinux_[0-9]+_[0-9]+_x86_64)$"
)
_ELF_MAGIC: Final[bytes] = b"\x7fELF"
_ELF_CLASS_64: Final[int] = 2
_ELF_MACHINE_X86_64: Final[int] = 62
_READ_CHUNK_BYTES: Final[int] = 65_536
_MAX_ARCHIVE_ENTRIES: Final[int] = 4096
_MAX_ARCHIVE_UNCOMPRESSED_BYTES: Final[int] = 256 * 1024 * 1024
_SUBPROCESS_TIMEOUT_SECONDS: Final[float] = 120.0
_MODULE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_ORCH_BINARY_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^orch(?:-[A-Za-z0-9._-]+)?$")
_RUST_TOOL_NAMES: Final[frozenset[str]] = frozenset({"rustc", "cargo", "rustup", "maturin"})

type ArtifactKind = Literal["wheel", "binary", "skill_bundle_archive", "skill_bundle_manifest"]


class ReleaseBundleError(RuntimeError):
    """Base error raised when release artifact contract verification fails."""

    code: str = "RELEASE_BUNDLE_INVALID"


class DependencyConfusionError(ReleaseBundleError):
    """Raised when an unprefixed or disallowed distribution name is encountered (D-01)."""

    code: str = "DEPENDENCY_CONFUSION_REJECTED"


class Sha256VerificationError(ReleaseBundleError):
    """Raised when SHA256SUMS is missing, malformed, or does not match an artifact."""

    code: str = "SHA256_VERIFICATION_FAILED"


class ArtifactMetadataError(ReleaseBundleError):
    """Raised when wheel/binary metadata violates D-01/D-02/D-03 contracts."""

    code: str = "ARTIFACT_METADATA_INVALID"


class OfflineInstallError(ReleaseBundleError):
    """Raised when offline ``--no-index --find-links`` installation or probing fails."""

    code: str = "OFFLINE_INSTALL_FAILED"


class ProtocolVersionError(ReleaseBundleError):
    """Raised when a worker or client protocol version is outside the compatible range."""

    code: str = "PROTOCOL_VERSION_INCOMPATIBLE"


class SkillBundleVerificationError(ReleaseBundleError):
    """Raised when a ``SkillBundleManifest`` archive fails structural or digest verification."""

    code: str = "SKILL_BUNDLE_INVALID"


@dataclass(frozen=True, slots=True)
class WheelInspection:
    filename: str
    product: str
    distribution: str
    version: str
    python_tag: str
    abi_tag: str
    platform_tag: str
    license_expression: str | None
    requires_dist: tuple[str, ...]
    sha256: str

    def to_dict(self) -> dict[str, object]:
        return {
            "filename": self.filename,
            "product": self.product,
            "distribution": self.distribution,
            "version": self.version,
            "python_tag": self.python_tag,
            "abi_tag": self.abi_tag,
            "platform_tag": self.platform_tag,
            "license": self.license_expression,
            "requires_dist": list(self.requires_dist),
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class BinaryInspection:
    filename: str
    version: str
    is_elf_x86_64: bool
    sha256: str

    def to_dict(self) -> dict[str, object]:
        return {
            "filename": self.filename,
            "version": self.version,
            "is_elf_x86_64": self.is_elf_x86_64,
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class SkillBundleReport:
    bundle_id: str
    bundle_version: str
    publisher: str
    license: str
    archive_digest: str
    skill_keys: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "bundle_id": self.bundle_id,
            "bundle_version": self.bundle_version,
            "publisher": self.publisher,
            "license": self.license,
            "archive_digest": self.archive_digest,
            "skill_keys": list(self.skill_keys),
        }


@dataclass(frozen=True, slots=True)
class ReleaseVerificationReport:
    release_dir: str
    verified_entries: int
    wheels: tuple[WheelInspection, ...]
    binaries: tuple[BinaryInspection, ...]
    skill_bundles: tuple[SkillBundleReport, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": True,
            "release_dir": self.release_dir,
            "verified_entries": self.verified_entries,
            "wheels": [item.to_dict() for item in self.wheels],
            "binaries": [item.to_dict() for item in self.binaries],
            "skill_bundles": [item.to_dict() for item in self.skill_bundles],
        }


@dataclass(frozen=True, slots=True)
class OfflineInstallReport:
    venv_dir: str
    installed_distributions: tuple[str, ...]
    verified_imports: tuple[str, ...]
    rustc_on_path: bool
    cargo_on_path: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": True,
            "venv_dir": self.venv_dir,
            "installed_distributions": list(self.installed_distributions),
            "verified_imports": list(self.verified_imports),
            "rustc_on_path": self.rustc_on_path,
            "cargo_on_path": self.cargo_on_path,
        }


def normalize_dist_name(name: str) -> str:
    """Apply PEP 503 distribution name normalization."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    """Parse ``MAJOR.MINOR.PATCH`` from a version string or ``orch --version`` output."""
    match = _SEMVER_RE.fullmatch(raw.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def check_worker_protocol_version(
    version: str,
    *,
    min_version: tuple[int, int, int] = ORCH_PROTOCOL_MIN_VERSION,
    max_exclusive: tuple[int, int, int] = ORCH_PROTOCOL_MAX_EXCLUSIVE,
) -> tuple[int, int, int]:
    """Validate that a worker/client version satisfies the supported compatibility range."""
    parsed = parse_semver(version)
    if parsed is None:
        raise ProtocolVersionError(f"invalid worker protocol version: {version!r}")
    if not (min_version <= parsed < max_exclusive):
        min_s = ".".join(str(x) for x in min_version)
        max_s = ".".join(str(x) for x in max_exclusive)
        raise ProtocolVersionError(f"incompatible worker version {version!r}; expected >={min_s},<{max_s}")
    return parsed


def validate_distribution_name(dist_name: str, *, allow_skm: bool = False) -> str:
    """Enforce D-01 prefixed ``academici-*`` names and reject PyPI-confusable short names."""
    normalized = normalize_dist_name(dist_name)
    if normalized in FORBIDDEN_UNPREFIXED_DISTRIBUTIONS:
        expected = PRODUCT_DISTRIBUTIONS[normalized]
        raise DependencyConfusionError(
            f"refusing unprefixed PyPI-confusable distribution {dist_name!r} (D-01); use {expected!r} instead"
        )
    allowed = set(DISTRIBUTION_TO_PRODUCT)
    if allow_skm:
        allowed.add("skm")
    if normalized not in allowed:
        raise DependencyConfusionError(
            f"disallowed distribution {dist_name!r}; expected one of {', '.join(sorted(allowed))}"
        )
    return normalized


def validate_safe_filename(filename: str) -> str:
    """Reject empty names, directory traversal, path separators, and NUL bytes."""
    if not filename or "/" in filename or "\\" in filename or "\x00" in filename or filename in {".", ".."}:
        raise Sha256VerificationError(f"unsafe artifact filename {filename!r}")
    return filename


def _validate_safe_rel_path(raw: str) -> str:
    cleaned = raw.removeprefix("./")
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise SkillBundleVerificationError(f"unsafe relative archive path {raw!r}")
    parts = cleaned.split("/")
    for part in parts:
        if part in {"", ".", ".."} or _SAFE_REL_PART_RE.fullmatch(part) is None:
            raise SkillBundleVerificationError(f"unsafe archive path component in {raw!r}")
    return "/".join(parts)


def compute_sha256_file(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a regular non-symlink file."""
    if path.is_symlink() or not path.is_file():
        raise Sha256VerificationError(f"artifact is missing or a symlink: {path}")
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse canonical ``SHA256SUMS`` content into ``{filename: sha256_hex64}``."""
    entries: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            raise Sha256VerificationError(f"malformed SHA256SUMS line {line_no}")
        digest = parts[0].lower()
        if _SHA256_HEX_RE.fullmatch(digest) is None:
            raise Sha256VerificationError(f"invalid SHA-256 hex digest on line {line_no}")
        raw_name = parts[1].strip()
        if raw_name.startswith("*"):
            raw_name = raw_name[1:]
        filename = validate_safe_filename(raw_name)
        if filename in entries:
            raise Sha256VerificationError(f"duplicate SHA256SUMS entry for {filename!r}")
        entries[filename] = digest
    if not entries:
        raise Sha256VerificationError("SHA256SUMS contains no entries")
    return entries


def generate_sha256sums(release_dir: Path, filenames: Sequence[str] | None = None) -> str:
    """Generate canonical sorted ``SHA256SUMS`` text for artifacts in ``release_dir``."""
    if filenames is None:
        names = sorted(
            item.name
            for item in release_dir.iterdir()
            if item.is_file() and not item.is_symlink() and item.name != "SHA256SUMS"
        )
    else:
        names = sorted(validate_safe_filename(name) for name in filenames)
    if not names:
        raise Sha256VerificationError(f"no artifacts found to hash in {release_dir}")
    lines = [f"{compute_sha256_file(release_dir / name)}  {name}" for name in names]
    return "\n".join(lines) + "\n"


def verify_sha256_file(path: Path, expected_sha256: str) -> str:
    """Verify ``path`` matches ``expected_sha256`` (hex64 or ``sha256:<hex64>``)."""
    expected = expected_sha256.lower().removeprefix("sha256:")
    if _SHA256_HEX_RE.fullmatch(expected) is None:
        raise Sha256VerificationError(f"invalid expected SHA-256 digest: {expected_sha256!r}")
    actual = compute_sha256_file(path)
    if actual != expected:
        raise Sha256VerificationError(f"SHA-256 mismatch for {path.name}: expected {expected}, got {actual}")
    return actual


def _extract_requirement_name(req_line: str) -> str | None:
    match = _REQ_NAME_RE.match(req_line)
    if match is None:
        return None
    return normalize_dist_name(match.group(1))


def _strip_requirement_marker(req_line: str) -> str:
    return req_line.split(";", 1)[0].strip()


def _has_direct_reference(req_line: str) -> bool:
    body = _strip_requirement_marker(req_line)
    if not body:
        return True
    if "@" in body or "://" in body or "/" in body or "\\" in body:
        return True
    lower = body.lower()
    return lower.endswith((".whl", ".tar.gz", ".zip")) or body.startswith(".")


def _validate_wheel_requires_dist(wheel_filename: str, req_line: str) -> None:
    if _has_direct_reference(req_line):
        raise DependencyConfusionError(
            f"wheel {wheel_filename!r} contains disallowed direct URL or path dependency "
            f"(Requires-Dist: {req_line!r})"
        )
    req_name = _extract_requirement_name(req_line)
    if req_name is None:
        raise ArtifactMetadataError(
            f"wheel {wheel_filename!r} contains unparseable Requires-Dist: {req_line!r}"
        )
    if req_name in FORBIDDEN_UNPREFIXED_DISTRIBUTIONS:
        raise DependencyConfusionError(
            f"wheel {wheel_filename!r} depends on unprefixed PyPI-confusable package {req_name!r} "
            f"(Requires-Dist: {req_line!r})"
        )


def _expand_wheel_tags(python_tag: str, abi_tag: str, platform_tag: str) -> frozenset[str]:
    return frozenset(
        f"{py}-{abi}-{plat}"
        for py in python_tag.split(".")
        for abi in abi_tag.split(".")
        for plat in platform_tag.split(".")
    )


def _parse_wheel_file_tags(wheel_text: str, filename: str) -> frozenset[str]:
    wheel_msg = EmailParser().parsestr(wheel_text)
    raw_tags = [str(item).strip() for item in wheel_msg.get_all("Tag", []) if str(item).strip()]
    if not raw_tags:
        raise ArtifactMetadataError(f"wheel {filename!r} .dist-info/WHEEL is missing Tag header")
    parsed: set[str] = set()
    for tag in raw_tags:
        parts = tag.split("-")
        if len(parts) != 3 or any(not part for part in parts):
            raise ArtifactMetadataError(f"wheel {filename!r} .dist-info/WHEEL has malformed Tag {tag!r}")
        parsed.add(tag)
    return frozenset(parsed)


def _is_linux_x86_64_platform_tag(platform_tag: str) -> bool:
    parts = [part for part in platform_tag.split(".") if part]
    return bool(parts) and all(_LINUX_X86_64_PLATFORM_RE.fullmatch(part) is not None for part in parts)


def _check_wheel_tags(
    *,
    product: str,
    filename: str,
    python_tag: str,
    abi_tag: str,
    platform_tag: str,
    check_abi3: bool,
) -> None:
    if not check_abi3:
        return
    if product == "orch":
        valid_abi3 = (
            python_tag == "cp312" and abi_tag == "abi3" and _is_linux_x86_64_platform_tag(platform_tag)
        )
        if not valid_abi3:
            raise ArtifactMetadataError(
                f"academici-orch wheel {filename!r} violates D-02 Linux x86-64 cp312-abi3 matrix "
                f"(got {python_tag}-{abi_tag}-{platform_tag})"
            )
    elif (python_tag, abi_tag, platform_tag) != ("py3", "none", "any"):
        raise ArtifactMetadataError(
            f"pure-Python wheel {filename!r} must use py3-none-any tag "
            f"(got {python_tag}-{abi_tag}-{platform_tag})"
        )


def _check_wheel_license(
    product: str, filename: str, license_val: str | None, *, check_licenses: bool
) -> None:
    if not check_licenses:
        return
    expected = EXPECTED_LICENSES.get(product)
    if expected is None:
        return
    if license_val is None or license_val.strip() not in expected:
        raise ArtifactMetadataError(
            f"wheel {filename!r} has license {license_val!r}; expected one of {sorted(expected)} (D-03)"
        )


def _is_bytecode_member(filename: str) -> bool:
    """Return ``True`` if ``filename`` is a ``.pyc``/``.pyo`` file or resides under ``__pycache__``."""
    parts = PurePosixPath(filename).parts
    return "__pycache__" in parts or filename.endswith((".pyc", ".pyo"))


def _parse_wheel_record_paths(record_text: str) -> frozenset[str]:
    """Parse member paths declared in a wheel's ``.dist-info/RECORD``."""
    paths: set[str] = set()
    for row in csv.reader(record_text.splitlines()):
        if row and row[0].strip():
            paths.add(row[0].strip())
    return frozenset(paths)


def _read_wheel_metadata_files(wheel_path: Path) -> tuple[str, str]:  # noqa: PLR0912 -- archive safety checks
    metadata_text: str | None = None
    wheel_text: str | None = None
    try:
        with zipfile.ZipFile(wheel_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_ARCHIVE_ENTRIES:
                raise ArtifactMetadataError(
                    f"wheel {wheel_path.name!r} exceeds maximum entry count ({len(infos)})"
                )
            total_uncompressed = 0
            for info in infos:
                total_uncompressed += max(0, info.file_size)
                if total_uncompressed > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    raise ArtifactMetadataError(
                        f"wheel {wheel_path.name!r} exceeds maximum uncompressed size"
                    )
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ArtifactMetadataError(
                        f"wheel {wheel_path.name!r} contains symlink {info.filename!r}"
                    )
                if (
                    info.filename.startswith("/")
                    or "\\" in info.filename
                    or "\x00" in info.filename
                    or ".." in Path(info.filename).parts
                ):
                    raise ArtifactMetadataError(
                        f"wheel {wheel_path.name!r} contains unsafe path {info.filename!r}"
                    )
                if _is_bytecode_member(info.filename):
                    raise ArtifactMetadataError(
                        f"wheel {wheel_path.name!r} ships disallowed bytecode/cache member {info.filename!r}"
                    )
                parts = PurePosixPath(info.filename).parts
                is_top_dist_info = len(parts) == 2 and parts[0].endswith(".dist-info")
                if is_top_dist_info and parts[1] == "METADATA":
                    if metadata_text is not None:
                        raise ArtifactMetadataError(
                            f"wheel {wheel_path.name!r} contains duplicate .dist-info/METADATA"
                        )
                    metadata_text = archive.read(info).decode("utf-8")
                elif is_top_dist_info and parts[1] == "WHEEL":
                    if wheel_text is not None:
                        raise ArtifactMetadataError(
                            f"wheel {wheel_path.name!r} contains duplicate .dist-info/WHEEL"
                        )
                    wheel_text = archive.read(info).decode("utf-8")
                elif is_top_dist_info and parts[1] == "RECORD":
                    record_text = archive.read(info).decode("utf-8")
                    for rec_path in sorted(_parse_wheel_record_paths(record_text)):
                        if _is_bytecode_member(rec_path):
                            raise ArtifactMetadataError(
                                f"wheel {wheel_path.name!r} RECORD lists disallowed bytecode/cache "
                                f"member {rec_path!r}"
                            )
    except (zipfile.BadZipFile, UnicodeDecodeError, OSError) as exc:
        raise ArtifactMetadataError(f"unreadable wheel archive {wheel_path.name!r}: {exc}") from exc
    if metadata_text is None or wheel_text is None:
        raise ArtifactMetadataError(f"wheel {wheel_path.name!r} is missing .dist-info/METADATA or WHEEL")
    return metadata_text, wheel_text


def inspect_wheel_metadata(
    wheel_path: Path,
    *,
    expected_sha256: str | None = None,
    check_licenses: bool = True,
    check_abi3: bool = True,
) -> WheelInspection:
    """Validate a wheel's filename, SHA-256, inner METADATA, D-01 deps, D-02 tags, and D-03 license."""
    actual_sha = (
        verify_sha256_file(wheel_path, expected_sha256)
        if expected_sha256 is not None
        else compute_sha256_file(wheel_path)
    )
    match = _WHEEL_RE.fullmatch(wheel_path.name)
    if match is None:
        raise ArtifactMetadataError(f"invalid wheel filename {wheel_path.name!r}")
    raw_dist, filename_ver, py_tag, abi_tag, plat_tag = match.groups()
    dist_name = validate_distribution_name(raw_dist)
    product = DISTRIBUTION_TO_PRODUCT[dist_name]

    metadata_text, wheel_text = _read_wheel_metadata_files(wheel_path)
    msg = EmailParser().parsestr(metadata_text)
    meta_name_raw = msg.get("Name")
    meta_version = msg.get("Version")
    if not isinstance(meta_name_raw, str) or not meta_name_raw.strip():
        raise ArtifactMetadataError(f"wheel {wheel_path.name!r} METADATA is missing Name")
    meta_dist = validate_distribution_name(meta_name_raw)
    if meta_dist != dist_name:
        raise DependencyConfusionError(
            f"wheel {wheel_path.name!r} filename declares {dist_name!r} but METADATA declares {meta_dist!r}"
        )
    if not isinstance(meta_version, str) or meta_version.strip() != filename_ver:
        raise ArtifactMetadataError(
            f"wheel {wheel_path.name!r} version mismatch: "
            f"filename={filename_ver!r}, METADATA={meta_version!r}"
        )

    raw_requires = [str(item) for item in msg.get_all("Requires-Dist", [])]
    for req in raw_requires:
        _validate_wheel_requires_dist(wheel_path.name, req)

    license_val = msg.get("License-Expression") or msg.get("License")
    license_str = license_val.strip() if isinstance(license_val, str) and license_val.strip() else None

    wheel_file_tags = _parse_wheel_file_tags(wheel_text, wheel_path.name)
    filename_tags = _expand_wheel_tags(py_tag, abi_tag, plat_tag)
    if wheel_file_tags != filename_tags:
        raise ArtifactMetadataError(
            f"wheel {wheel_path.name!r} filename tags {sorted(filename_tags)} do not match "
            f".dist-info/WHEEL Tag headers {sorted(wheel_file_tags)}"
        )
    _check_wheel_tags(
        product=product,
        filename=wheel_path.name,
        python_tag=py_tag,
        abi_tag=abi_tag,
        platform_tag=plat_tag,
        check_abi3=check_abi3,
    )
    for tag in sorted(wheel_file_tags):
        tag_py, tag_abi, tag_plat = tag.split("-")
        _check_wheel_tags(
            product=product,
            filename=wheel_path.name,
            python_tag=tag_py,
            abi_tag=tag_abi,
            platform_tag=tag_plat,
            check_abi3=check_abi3,
        )
    _check_wheel_license(product, wheel_path.name, license_str, check_licenses=check_licenses)

    return WheelInspection(
        filename=wheel_path.name,
        product=product,
        distribution=dist_name,
        version=filename_ver,
        python_tag=py_tag,
        abi_tag=abi_tag,
        platform_tag=plat_tag,
        license_expression=license_str,
        requires_dist=tuple(raw_requires),
        sha256=actual_sha,
    )


def _is_elf_x86_64(path: Path) -> bool:
    with path.open("rb") as handle:
        header = handle.read(20)
    if len(header) < 20 or header[:4] != _ELF_MAGIC:
        return False
    elf_class = header[4]
    machine = int.from_bytes(header[18:20], "little")
    return elf_class == _ELF_CLASS_64 and machine == _ELF_MACHINE_X86_64


def inspect_orch_binary(
    binary_path: Path,
    *,
    expected_sha256: str | None = None,
    require_elf_x86_64: bool = False,
) -> BinaryInspection:
    """Verify standalone ``orch`` CLI binary checksum, executability, ELF header, and compatible version."""
    actual_sha = (
        verify_sha256_file(binary_path, expected_sha256)
        if expected_sha256 is not None
        else compute_sha256_file(binary_path)
    )
    info = binary_path.stat()
    if not (info.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)):
        raise ArtifactMetadataError(f"orch binary {binary_path.name!r} is not executable")
    elf_ok = _is_elf_x86_64(binary_path)
    if require_elf_x86_64 and not elf_ok:
        raise ArtifactMetadataError(
            f"orch binary {binary_path.name!r} is not a Linux x86-64 ELF64 binary (D-02)"
        )
    try:
        proc = subprocess.run(
            [str(binary_path), "--version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            env={},
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ArtifactMetadataError(f"failed executing {binary_path.name!r} --version: {exc}") from exc
    if proc.returncode != 0:
        raise ArtifactMetadataError(
            f"{binary_path.name!r} --version exited with code {proc.returncode}: {proc.stderr.strip()}"
        )
    raw_ver = (proc.stdout or proc.stderr or "").strip()
    parsed = check_worker_protocol_version(raw_ver)
    norm_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    return BinaryInspection(
        filename=binary_path.name,
        version=norm_ver,
        is_elf_x86_64=elf_ok,
        sha256=actual_sha,
    )


def _extract_skill_bundle_files(raw: bytes) -> dict[str, bytes]:  # noqa: PLR0912 -- zip/tar safety checks
    files: dict[str, bytes] = {}
    total_bytes = 0
    try:
        if raw[:4].startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                infos = zf.infolist()
                if len(infos) > _MAX_ARCHIVE_ENTRIES:
                    raise SkillBundleVerificationError("skill bundle exceeds maximum entry count")
                for info in infos:
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise SkillBundleVerificationError(f"symlink forbidden in bundle: {info.filename!r}")
                    if info.is_dir() or info.filename.endswith("/"):
                        continue
                    rel = _validate_safe_rel_path(info.filename)
                    if rel in files:
                        raise SkillBundleVerificationError(f"duplicate file in bundle: {rel!r}")
                    data = zf.read(info)
                    total_bytes += len(data)
                    if total_bytes > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                        raise SkillBundleVerificationError("skill bundle exceeds maximum uncompressed size")
                    files[rel] = data
        else:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
                entries = 0
                for member in tf:
                    entries += 1
                    if entries > _MAX_ARCHIVE_ENTRIES:
                        raise SkillBundleVerificationError("skill bundle exceeds maximum entry count")
                    if member.issym() or member.islnk():
                        raise SkillBundleVerificationError(
                            f"symlink/hardlink forbidden in bundle: {member.name!r}"
                        )
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise SkillBundleVerificationError(
                            f"unsupported tar entry in bundle: {member.name!r}"
                        )
                    rel = _validate_safe_rel_path(member.name)
                    if rel in files:
                        raise SkillBundleVerificationError(f"duplicate file in bundle: {rel!r}")
                    stream = tf.extractfile(member)
                    if stream is None:
                        raise SkillBundleVerificationError(f"unreadable tar member: {rel!r}")
                    with stream:
                        data = stream.read(_MAX_ARCHIVE_UNCOMPRESSED_BYTES - total_bytes + 1)
                    total_bytes += len(data)
                    if total_bytes > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                        raise SkillBundleVerificationError("skill bundle exceeds maximum uncompressed size")
                    files[rel] = data
    except SkillBundleVerificationError:
        raise
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError) as exc:
        raise SkillBundleVerificationError(f"corrupted skill bundle archive: {exc}") from exc
    return files


def _compute_resource_digest(skill_files: Mapping[str, bytes]) -> str:
    lines: list[str] = []
    for rel in sorted(skill_files):
        f_digest = "sha256:" + hashlib.sha256(skill_files[rel]).hexdigest()
        lines.append(f"{rel}\t{f_digest}")
    payload = ("\n".join(lines) + "\n").encode("utf-8") if lines else b""
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _verify_skill_bundle_entry(
    entry: Mapping[str, object],
    all_files: Mapping[str, bytes],
) -> str:
    key = entry.get("key")
    path = entry.get("path")
    digest = entry.get("digest")
    roles = entry.get("roles")
    if not isinstance(key, str) or not key.strip():
        raise SkillBundleVerificationError("skill bundle entry missing key")
    if not isinstance(path, str) or not path.strip():
        raise SkillBundleVerificationError(f"skill bundle entry {key!r} missing path")
    if not isinstance(digest, str) or _DIGEST_RE.fullmatch(digest) is None:
        raise SkillBundleVerificationError(f"skill bundle entry {key!r} has invalid digest {digest!r}")
    if not isinstance(roles, list) or not roles:
        raise SkillBundleVerificationError(f"skill bundle entry {key!r} missing roles")

    safe_path = _validate_safe_rel_path(path)
    if safe_path in all_files:
        if safe_path != "SKILL.md" and not safe_path.endswith("/SKILL.md"):
            raise SkillBundleVerificationError(f"skill {key!r} path {safe_path!r} is not SKILL.md")
        actual = "sha256:" + hashlib.sha256(all_files[safe_path]).hexdigest()
    else:
        prefix = safe_path.rstrip("/") + "/"
        matched = {
            rel.removeprefix(prefix): data for rel, data in all_files.items() if rel.startswith(prefix)
        }
        if "SKILL.md" not in matched:
            raise SkillBundleVerificationError(f"skill {key!r} missing SKILL.md under {safe_path!r}")
        actual = _compute_resource_digest(matched)

    if actual != digest:
        raise SkillBundleVerificationError(
            f"digest mismatch for bundled skill {key!r}: expected {digest}, got {actual}"
        )
    return key


def verify_skill_bundle_files(
    archive_path: Path,
    manifest_path: Path,
    *,
    expected_bundle_id: str | None = None,
    expected_publisher: str | None = None,
) -> SkillBundleReport:
    """Verify a standalone ``SkillBundleManifest`` v1 archive without importing planner/orch/skills."""
    if archive_path.is_symlink() or not archive_path.is_file():
        raise SkillBundleVerificationError(f"skill bundle archive missing or symlink: {archive_path}")
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise SkillBundleVerificationError(f"skill bundle manifest missing or symlink: {manifest_path}")
    try:
        loaded: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        raise SkillBundleVerificationError(f"invalid manifest JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise SkillBundleVerificationError("SkillBundleManifest must be a JSON object")
    manifest = cast("dict[str, object]", loaded)

    if manifest.get("schema_version") != "v1":
        raise SkillBundleVerificationError(
            f"unsupported SkillBundleManifest schema_version: {manifest.get('schema_version')!r}"
        )
    bundle_id = manifest.get("bundle_id")
    bundle_version = manifest.get("bundle_version")
    publisher = manifest.get("publisher")
    license_id = manifest.get("license")
    archive_digest = manifest.get("archive_digest")
    raw_skills = manifest.get("skills")
    if (
        not isinstance(bundle_id, str)
        or not isinstance(bundle_version, str)
        or not isinstance(publisher, str)
        or not isinstance(license_id, str)
        or not isinstance(archive_digest, str)
        or _DIGEST_RE.fullmatch(archive_digest) is None
        or not isinstance(raw_skills, list)
        or not raw_skills
    ):
        raise SkillBundleVerificationError("SkillBundleManifest is missing required fields")
    if expected_bundle_id is not None and bundle_id != expected_bundle_id:
        raise SkillBundleVerificationError(f"expected bundle_id {expected_bundle_id!r}, got {bundle_id!r}")
    if expected_publisher is not None and publisher != expected_publisher:
        raise SkillBundleVerificationError(f"expected publisher {expected_publisher!r}, got {publisher!r}")

    raw_archive = archive_path.read_bytes()
    actual_archive_digest = "sha256:" + hashlib.sha256(raw_archive).hexdigest()
    if actual_archive_digest != archive_digest:
        raise Sha256VerificationError(
            f"skill bundle archive digest mismatch for {archive_path.name}: "
            f"expected {archive_digest}, got {actual_archive_digest}"
        )

    all_files = _extract_skill_bundle_files(raw_archive)
    keys: list[str] = []
    for item in cast("list[object]", raw_skills):
        if not isinstance(item, Mapping):
            raise SkillBundleVerificationError("skill entry must be a JSON object")
        keys.append(_verify_skill_bundle_entry(cast("Mapping[str, object]", item), all_files))

    return SkillBundleReport(
        bundle_id=bundle_id,
        bundle_version=bundle_version,
        publisher=publisher,
        license=license_id,
        archive_digest=actual_archive_digest,
        skill_keys=tuple(sorted(keys)),
    )


def _classify_artifact(filename: str) -> ArtifactKind:
    if filename.endswith(".whl"):
        return "wheel"
    if _SKILL_BUNDLE_ARCHIVE_RE.fullmatch(filename):
        return "skill_bundle_archive"
    if _SKILL_BUNDLE_MANIFEST_RE.fullmatch(filename):
        return "skill_bundle_manifest"
    if _ORCH_BINARY_NAME_RE.fullmatch(filename) and not filename.endswith(".json") and ".tar" not in filename:
        return "binary"
    raise DependencyConfusionError(f"unrecognized or disallowed release artifact filename {filename!r}")


def verify_release_directory(  # noqa: PLR0912 -- explicit verification switches
    release_dir: Path,
    *,
    required_products: Sequence[str] = (),
    require_no_unlisted: bool = True,
    check_licenses: bool = True,
    check_abi3: bool = True,
    require_elf_x86_64: bool = False,
) -> ReleaseVerificationReport:
    """Verify ``SHA256SUMS`` and all artifacts in ``release_dir`` against D-01/D-02/D-03 contracts."""
    if release_dir.is_symlink() or not release_dir.is_dir():
        raise Sha256VerificationError(f"release directory does not exist: {release_dir}")
    sums_path = release_dir / "SHA256SUMS"
    if sums_path.is_symlink() or not sums_path.is_file():
        raise Sha256VerificationError(f"missing SHA256SUMS in {release_dir}")
    sums = parse_sha256sums(sums_path.read_text(encoding="utf-8"))

    if require_no_unlisted:
        for child in sorted(release_dir.iterdir()):
            if child.name == "SHA256SUMS":
                continue
            if child.name not in sums:
                raise Sha256VerificationError(
                    f"unlisted artifact {child.name!r} present in {release_dir} (missing from SHA256SUMS)"
                )

    wheels: list[WheelInspection] = []
    binaries: list[BinaryInspection] = []
    bundle_archives: dict[tuple[str, str], Path] = {}
    bundle_manifests: dict[tuple[str, str], Path] = {}

    for filename, expected_sha in sorted(sums.items()):
        artifact_path = release_dir / filename
        kind = _classify_artifact(filename)
        if kind == "wheel":
            wheels.append(
                inspect_wheel_metadata(
                    artifact_path,
                    expected_sha256=expected_sha,
                    check_licenses=check_licenses,
                    check_abi3=check_abi3,
                )
            )
        elif kind == "binary":
            binaries.append(
                inspect_orch_binary(
                    artifact_path,
                    expected_sha256=expected_sha,
                    require_elf_x86_64=require_elf_x86_64,
                )
            )
        elif kind == "skill_bundle_archive":
            verify_sha256_file(artifact_path, expected_sha)
            match = _SKILL_BUNDLE_ARCHIVE_RE.fullmatch(filename)
            if match is not None:
                bundle_archives[(match.group(1), match.group(2))] = artifact_path
        else:
            verify_sha256_file(artifact_path, expected_sha)
            match = _SKILL_BUNDLE_MANIFEST_RE.fullmatch(filename)
            if match is not None:
                bundle_manifests[(match.group(1), match.group(2))] = artifact_path

    if set(bundle_archives) != set(bundle_manifests):
        raise SkillBundleVerificationError(
            "mismatched skill bundle archive/manifest pairs in release directory"
        )
    skill_bundles = tuple(
        verify_skill_bundle_files(
            bundle_archives[key],
            bundle_manifests[key],
            expected_bundle_id=key[0],
        )
        for key in sorted(bundle_archives)
    )

    present_products = {w.product for w in wheels}
    if binaries:
        present_products.add("orch")
    for required in required_products:
        if required not in present_products:
            raise ArtifactMetadataError(f"required product {required!r} is missing from {release_dir}")

    return ReleaseVerificationReport(
        release_dir=str(release_dir),
        verified_entries=len(sums),
        wheels=tuple(wheels),
        binaries=tuple(binaries),
        skill_bundles=skill_bundles,
    )


def build_rustless_path(base_path: str | None = None) -> str:
    """Return a sanitized ``PATH`` excluding any directory containing ``rustc``, ``cargo``, or ``maturin``."""
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        if not entry:
            continue
        folder = Path(entry)
        if not folder.is_dir():
            continue
        if any((folder / tool).exists() for tool in _RUST_TOOL_NAMES):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def _parse_install_spec_name(spec: str) -> str:
    if _has_direct_reference(spec):
        raise DependencyConfusionError(
            f"direct URL or local path install requirement rejected (must resolve from SHA256SUMS): {spec!r}"
        )
    req_name = _extract_requirement_name(spec)
    if req_name is None:
        raise DependencyConfusionError(f"cannot parse distribution name from requirement {spec!r}")
    return validate_distribution_name(req_name)


def _abs_preserving_leaf_symlink(path: Path) -> Path:
    """Convert ``path`` to an absolute path without resolving a symlink at the leaf."""
    return Path(os.path.abspath(path))


def _stage_verified_wheels(
    release_dir: Path,
    wheels: Sequence[WheelInspection],
    staging_dir: Path,
) -> dict[tuple[str, str], tuple[WheelInspection, Path]]:
    """Copy only SHA256SUMS-verified wheels into an isolated find-links staging directory."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged: dict[tuple[str, str], tuple[WheelInspection, Path]] = {}
    for wheel in wheels:
        src = release_dir / wheel.filename
        verify_sha256_file(src, wheel.sha256)
        dest = staging_dir / wheel.filename
        shutil.copy2(src, dest)
        verify_sha256_file(dest, wheel.sha256)
        key = (wheel.distribution, wheel.version)
        if key in staged:
            raise ArtifactMetadataError(
                f"duplicate verified wheel for {wheel.distribution}=={wheel.version} in SHA256SUMS"
            )
        staged[key] = (wheel, dest)
    return staged


def _verify_installed_internal_distributions(
    venv_py: Path,
    *,
    staged_wheels: Mapping[tuple[str, str], tuple[WheelInspection, Path]],
    cwd: str,
    env: Mapping[str, str],
) -> None:
    """Verify every installed internal distribution in ``venv_py`` matches a SHA256SUMS-verified wheel."""
    probe_script = (
        "import hashlib, importlib.metadata as m, json, re\n"
        "from pathlib import Path\n"
        "out = []\n"
        "for dist in m.distributions():\n"
        "    raw_name = dist.metadata.get('Name') or ''\n"
        "    norm = re.sub(r'[-_.]+', '-', raw_name.strip()).lower()\n"
        "    dist_path = getattr(dist, '_path', None)\n"
        "    dist_info_dir = Path(dist_path).name if dist_path is not None else None\n"
        "    files = {}\n"
        "    for f in dist.files or ():\n"
        "        rel = f.as_posix()\n"
        "        if dist_info_dir is not None:\n"
        "            if rel == f'{dist_info_dir}/RECORD':\n"
        "                continue\n"
        "        elif len(f.parts) == 2 and f.parts[0].endswith('.dist-info') and f.parts[1] == 'RECORD':\n"
        "            continue\n"
        "        p = Path(dist.locate_file(f))\n"
        "        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None\n"
        "    out.append({'name': norm, 'version': dist.version, 'files': files})\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [str(venv_py), "-I", "-c", probe_script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise OfflineInstallError(f"failed inspecting installed distributions in venv: {proc.stderr.strip()}")
    installed = cast("list[dict[str, object]]", json.loads(proc.stdout))
    for item in installed:
        dist_name = str(item["name"])
        dist_version = str(item["version"])
        if dist_name in FORBIDDEN_UNPREFIXED_DISTRIBUTIONS:
            raise DependencyConfusionError(
                f"unprefixed PyPI-confusable distribution {dist_name!r} was installed into offline venv"
            )
        if dist_name not in DISTRIBUTION_TO_PRODUCT:
            continue
        matched = staged_wheels.get((dist_name, dist_version))
        if matched is None:
            raise Sha256VerificationError(
                f"installed internal distribution {dist_name}=={dist_version} is not listed in SHA256SUMS"
            )
        wheel_info, wheel_path = matched
        installed_files = cast("dict[str, str | None]", item["files"])
        with zipfile.ZipFile(wheel_path, "r") as zf:
            dist_info_dirs = {
                PurePosixPath(m.filename).parts[0]
                for m in zf.infolist()
                if len(PurePosixPath(m.filename).parts) == 2
                and PurePosixPath(m.filename).parts[0].endswith(".dist-info")
                and PurePosixPath(m.filename).parts[1] in {"METADATA", "WHEEL"}
            }
            if len(dist_info_dirs) != 1:
                raise ArtifactMetadataError(
                    f"wheel {wheel_info.filename!r} must contain exactly one top-level .dist-info directory"
                )
            dist_record_path = f"{next(iter(dist_info_dirs))}/RECORD"
            expected_hashes: dict[str, str] = {}
            wheel_record_paths: set[str] = set()
            for member in zf.infolist():
                if _is_bytecode_member(member.filename):
                    raise ArtifactMetadataError(
                        f"wheel {wheel_info.filename!r} ships disallowed bytecode/cache member "
                        f"{member.filename!r}"
                    )
                if member.is_dir():
                    continue
                if member.filename == dist_record_path:
                    wheel_record_paths.update(_parse_wheel_record_paths(zf.read(member).decode("utf-8")))
                    continue
                expected_hashes[member.filename] = hashlib.sha256(zf.read(member)).hexdigest()
        for rec_path in sorted(wheel_record_paths):
            if _is_bytecode_member(rec_path):
                raise ArtifactMetadataError(
                    f"wheel {wheel_info.filename!r} RECORD lists disallowed bytecode/cache member "
                    f"{rec_path!r}"
                )
        # Exclude only installer-generated __pycache__/*.pyc on disk that were NOT in the wheel's RECORD.
        effective_installed = {
            rel_path: digest
            for rel_path, digest in installed_files.items()
            if not (_is_bytecode_member(rel_path) and rel_path not in wheel_record_paths)
        }
        for rel_path, expected_hash in expected_hashes.items():
            actual_hash = effective_installed.get(rel_path)
            if actual_hash != expected_hash:
                raise Sha256VerificationError(
                    f"installed file {rel_path!r} for {wheel_info.filename!r} does not match "
                    f"SHA256SUMS-verified wheel (expected {expected_hash}, got {actual_hash})"
                )


def verify_offline_wheel_install(  # noqa: PLR0912, PLR0913 -- explicit offline install verification args
    release_dir: Path,
    *,
    distributions: Sequence[str],
    target_venv: Path,
    python_executable: Path | None = None,
    uv_cache_dir: Path | None = None,
    expected_imports: Sequence[str] = (),
    no_deps: bool = False,
    check_licenses: bool = True,
    check_abi3: bool = True,
) -> OfflineInstallReport:
    """Verify ``SHA256SUMS`` and install verified wheels via ``--no-index --find-links`` without Rust."""
    if not distributions:
        raise OfflineInstallError("at least one distribution requirement is required")
    for spec in distributions:
        _parse_install_spec_name(spec)

    if release_dir.is_symlink() or not release_dir.is_dir():
        raise Sha256VerificationError(f"release directory does not exist or is a symlink: {release_dir}")
    if target_venv.is_symlink():
        raise OfflineInstallError(f"target venv path must not be a symlink: {target_venv}")
    if uv_cache_dir is not None and uv_cache_dir.is_symlink():
        raise OfflineInstallError(f"uv_cache_dir path must not be a symlink: {uv_cache_dir}")

    abs_release_dir = _abs_preserving_leaf_symlink(release_dir)
    abs_target_venv = _abs_preserving_leaf_symlink(target_venv)
    abs_uv_cache = _abs_preserving_leaf_symlink(uv_cache_dir) if uv_cache_dir is not None else None
    abs_py_exe = (
        str(_abs_preserving_leaf_symlink(python_executable))
        if python_executable is not None
        else sys.executable
    )

    report = verify_release_directory(
        abs_release_dir,
        require_no_unlisted=False,
        check_licenses=check_licenses,
        check_abi3=check_abi3,
    )

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise OfflineInstallError("uv executable is required for offline wheel install verification")

    rustless_path = build_rustless_path()
    if (
        shutil.which("rustc", path=rustless_path) is not None
        or shutil.which("cargo", path=rustless_path) is not None
    ):
        raise OfflineInstallError("failed to construct a rustless PATH without rustc/cargo")

    with tempfile.TemporaryDirectory(prefix="planner-offline-home-") as tmp_home:
        verified_links_dir = Path(tmp_home) / "verified-wheels"
        staged_wheels = _stage_verified_wheels(abs_release_dir, report.wheels, verified_links_dir)

        env: dict[str, str] = {
            "HOME": tmp_home,
            "PATH": rustless_path,
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
        if abs_uv_cache is not None:
            env["UV_CACHE_DIR"] = str(abs_uv_cache)
        else:
            env["UV_CACHE_DIR"] = str(Path(tmp_home) / "uv-cache")

        venv_proc = subprocess.run(
            [uv_bin, "venv", "--python", abs_py_exe, str(abs_target_venv)],
            cwd=tmp_home,
            env=env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if venv_proc.returncode != 0:
            raise OfflineInstallError(f"uv venv failed: {venv_proc.stderr.strip()}")

        venv_py = abs_target_venv / "bin" / "python"
        install_cmd = [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(venv_py),
            "--no-index",
            "--find-links",
            str(verified_links_dir),
            "--reinstall",
        ]
        if no_deps:
            install_cmd.append("--no-deps")
        install_cmd.extend(distributions)

        install_proc = subprocess.run(
            install_cmd,
            cwd=tmp_home,
            env=env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if install_proc.returncode != 0:
            detail = install_proc.stderr.strip() or install_proc.stdout.strip()
            raise OfflineInstallError(f"offline --no-index install failed: {detail}")

        _verify_installed_internal_distributions(
            venv_py,
            staged_wheels=staged_wheels,
            cwd=tmp_home,
            env=env,
        )

        verified: list[str] = []
        for module_name in expected_imports:
            if _MODULE_NAME_RE.fullmatch(module_name) is None:
                raise OfflineInstallError(f"invalid expected import module name: {module_name!r}")
            probe = subprocess.run(
                [
                    str(venv_py),
                    "-I",
                    "-c",
                    "import importlib, sys; importlib.import_module(sys.argv[1])",
                    module_name,
                ],
                cwd=tmp_home,
                env=env,
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_SECONDS,
                check=False,
            )
            if probe.returncode != 0:
                raise OfflineInstallError(
                    f"failed importing {module_name!r} from clean venv: {probe.stderr.strip()}"
                )
            verified.append(module_name)

    return OfflineInstallReport(
        venv_dir=str(abs_target_venv),
        installed_distributions=tuple(distributions),
        verified_imports=tuple(verified),
        rustc_on_path=False,
        cargo_on_path=False,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_release_bundle.py",
        description="Verify offline release bundles (D-01/D-02/D-03, SHA256SUMS, --no-index, skill bundles).",
    )
    parser.add_argument(
        "--release-dir", type=Path, help="Release directory containing SHA256SUMS and artifacts"
    )
    parser.add_argument(
        "--require-product",
        action="append",
        default=[],
        choices=("ai-core", "orch", "planner", "skills"),
        help="Require that this product is present in the verified release directory",
    )
    parser.add_argument("--allow-unlisted", action="store_true", help="Allow extra files not in SHA256SUMS")
    parser.add_argument("--skip-license-check", action="store_true", help="Skip D-03 license assertions")
    parser.add_argument("--skip-abi3-check", action="store_true", help="Skip D-02 cp312-abi3 tag check")
    parser.add_argument("--require-elf", action="store_true", help="Require Linux x86-64 ELF64 orch binary")
    parser.add_argument("--install-venv", type=Path, help="Optional target venv for offline --no-index test")
    parser.add_argument(
        "--install-dist",
        action="append",
        default=[],
        help="Distribution requirement to install into --install-venv (repeatable)",
    )
    parser.add_argument("--no-deps", action="store_true", help="Pass --no-deps to offline pip install")
    parser.add_argument(
        "--expect-import",
        action="append",
        default=[],
        help="Module name to import from --install-venv outside any checkout (repeatable)",
    )
    parser.add_argument(
        "--verify-skill-bundle",
        nargs=2,
        metavar=("ARCHIVE", "MANIFEST"),
        type=Path,
        help="Verify a standalone SkillBundleManifest archive and manifest pair",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    return parser


def _emit(payload: Mapping[str, object], *, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        status = "OK" if payload.get("ok") else f"ERROR ({payload.get('code', 'UNKNOWN')})"
        detail = payload.get("message") or payload.get("release_dir") or payload.get("bundle_id") or ""
        sys.stdout.write(f"{status}: {detail}\n")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for offline release artifact verification."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.release_dir is None and args.verify_skill_bundle is None:
        parser.error("either --release-dir or --verify-skill-bundle is required")

    try:
        result: dict[str, object] = {"ok": True}
        if args.release_dir is not None:
            report = verify_release_directory(
                args.release_dir,
                required_products=tuple(args.require_product),
                require_no_unlisted=not args.allow_unlisted,
                check_licenses=not args.skip_license_check,
                check_abi3=not args.skip_abi3_check,
                require_elf_x86_64=bool(args.require_elf),
            )
            result["release"] = report.to_dict()
            if args.install_venv is not None:
                install_report = verify_offline_wheel_install(
                    args.release_dir,
                    distributions=tuple(args.install_dist),
                    target_venv=args.install_venv,
                    expected_imports=tuple(args.expect_import),
                    no_deps=bool(args.no_deps),
                    check_licenses=not args.skip_license_check,
                    check_abi3=not args.skip_abi3_check,
                )
                result["offline_install"] = install_report.to_dict()
        if args.verify_skill_bundle is not None:
            archive_path, manifest_path = args.verify_skill_bundle
            bundle_report = verify_skill_bundle_files(archive_path, manifest_path)
            result["skill_bundle"] = bundle_report.to_dict()
    except ReleaseBundleError as exc:
        err_payload: dict[str, object] = {"ok": False, "code": exc.code, "message": str(exc)}
        _emit(err_payload, as_json=bool(args.as_json))
        return 1

    _emit(result, as_json=bool(args.as_json))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
