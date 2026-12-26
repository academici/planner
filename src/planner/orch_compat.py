"""Orch CLI and ``orch_native`` wheel compatibility, isolation, and explicit provisioning.

Implements all four cases of the ``planner`` <-> ``orch`` compatibility matrix without
performing network downloads during normal command execution:

1. ``missing``: neither ``orch`` CLI nor ``orch_native`` is installed.
2. ``compatible``: compatible ``orch`` CLI on ``PATH`` and compatible ``orch_native`` wheel.
3. ``cli_only``: compatible ``orch`` CLI on ``PATH``, ``orch_native`` wheel missing.
4. ``incompatible``: external ``orch`` version outside planner's compatibility range; planner
   isolates a compatible ``orch`` CLI + ``orch_native`` wheel inside ``<state_dir>/orch-compat/``
   while keeping the external ``orch`` untouched and reporting both versions in ``doctor``.
"""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import BackendUnavailable, CapabilityUnavailable, ValidationFailed
from planner.platform.fs.atomic_write import atomic_write
from planner.platform.fs.safe_paths import safe_join

__all__ = [
    "ORCH_COMPATIBLE_SPEC",
    "ORCH_CONTRACT_VERSION",
    "ORCH_MAX_EXCLUSIVE_VERSION",
    "ORCH_MIN_VERSION",
    "REQUIRED_NATIVE_SYMBOLS",
    "MatrixCase",
    "OrchArtifactBundle",
    "OrchCliInfo",
    "OrchCompatibilityReport",
    "OrchDoctorCheck",
    "OrchExecResult",
    "OrchInstallResult",
    "OrchWheelInfo",
    "activate_isolated_wheel",
    "default_state_dir",
    "detect_orch_compatibility",
    "ensure_orch",
    "is_version_compatible",
    "isolated_root",
    "parse_semver",
    "remove_planner_orch",
    "resolve_orch_cli",
    "run_orch_direct",
]

ORCH_MIN_VERSION: tuple[int, int, int] = (0, 1, 0)
ORCH_MAX_EXCLUSIVE_VERSION: tuple[int, int, int] = (0, 2, 0)
ORCH_COMPATIBLE_SPEC = ">=0.1.0,<0.2.0"
ORCH_CONTRACT_VERSION = "v1"
REQUIRED_NATIVE_SYMBOLS: tuple[str, ...] = (
    "select_ready_tasks",
    "decide_advance",
    "route_role",
    "estimate_tokens",
    "verify_finalization",
    "evaluate_host_policy",
)

type MatrixCase = Literal["missing", "compatible", "cli_only", "incompatible"]
type EffectiveMode = Literal["external", "isolated", "cli_only", "unavailable"]

_SEMVER_RE = re.compile(r"(?:^|\b)(?:orch\s+)?v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\b")
_DIST_NAME_PREFIXES = ("academici_orch-", "academici-orch-")
_WHEEL_MAX_ENTRIES = 4096
_WHEEL_MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
_SECRET_ENV_RE = re.compile(
    r"(?i)(?:^PLANNER_(?:DATABASE|TOKEN|PEPPER|FIRST_ADMIN|PG_)|SECRET|PASSWORD|PASSWD|PEPPER|CREDENTIAL|_TOKEN$)"
)


def default_state_dir(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Resolve planner's state directory without requiring an initialized bootstrap."""
    env = os.environ if environ is None else environ
    resolved_home = Path(env["HOME"]) if "HOME" in env else (home or Path.home())
    if explicit := env.get("PLANNER_STATE_DIR"):
        return Path(explicit).expanduser().absolute()
    xdg = env.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser().absolute() if xdg else (resolved_home / ".local/state")
    return base / "planner"


def isolated_root(state_dir: Path) -> Path:
    """Return planner's isolated ``orch`` environment root inside ``state_dir``."""
    return state_dir / "orch-compat" / "isolated"


def _isolated_bin_dir(state_dir: Path) -> Path:
    return isolated_root(state_dir) / "bin"


def _isolated_site_dir(state_dir: Path) -> Path:
    return isolated_root(state_dir) / "site-packages"


def _isolated_manifest_path(state_dir: Path) -> Path:
    return isolated_root(state_dir) / "manifest.json"


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    """Parse ``MAJOR.MINOR.PATCH`` from a version string or ``orch --version`` output."""
    if not raw:
        return None
    match = _SEMVER_RE.search(raw.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_version_compatible(raw_version: str | None) -> bool:
    """Return ``True`` when ``raw_version`` satisfies planner's ``orch`` compatibility range."""
    parsed = parse_semver(raw_version)
    if parsed is None:
        return False
    return ORCH_MIN_VERSION <= parsed < ORCH_MAX_EXCLUSIVE_VERSION


@dataclass(frozen=True, slots=True)
class OrchCliInfo:
    path: Path
    version: str | None
    compatible: bool
    reason: str


@dataclass(frozen=True, slots=True)
class OrchWheelInfo:
    version: str | None
    location: Path | None
    compatible: bool
    missing_symbols: tuple[str, ...]
    contract_version: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class OrchDoctorCheck:
    check_id: str
    level: Literal["ok", "warn", "error"]
    detail: str
    metadata: dict[str, object]


@dataclass(frozen=True, slots=True)
class OrchCompatibilityReport:
    matrix_case: MatrixCase
    effective_mode: EffectiveMode
    required_spec: str
    required_contract: str
    external_cli: OrchCliInfo | None
    environment_wheel: OrchWheelInfo | None
    isolated_cli: OrchCliInfo | None
    isolated_wheel: OrchWheelInfo | None
    active_cli_path: Path | None
    active_cli_version: str | None
    active_wheel_version: str | None
    active_wheel_location: Path | None
    external_untouched: bool = True
    network_used: bool = False

    def doctor_checks(self) -> tuple[OrchDoctorCheck, ...]:
        """Render ``planner doctor`` checks showing both external and isolated versions when applicable."""
        checks: list[OrchDoctorCheck] = []
        ext_ver = self.external_cli.version if self.external_cli is not None else None
        iso_ver = self.isolated_cli.version if self.isolated_cli is not None else None

        if self.effective_mode == "isolated":
            compat_level: Literal["ok", "warn", "error"] = "ok"
            if self.matrix_case == "cli_only":
                ext_path = self.external_cli.path if self.external_cli else ""
                compat_detail = (
                    f"case=cli_only; external_cli={ext_ver} ({ext_path}, active); "
                    f"isolated_wheel={self.active_wheel_version or 'unknown'} (active in planner env)"
                )
            elif ext_ver is not None:
                compat_detail = (
                    f"case={self.matrix_case}; external_orch={ext_ver or 'unknown'} "
                    f"(incompatible, preserved untouched); "
                    f"isolated_orch={iso_ver or self.active_wheel_version or 'unknown'} "
                    f"(active in planner env)"
                )
            else:
                compat_detail = (
                    f"case={self.matrix_case}; external_orch=absent; "
                    f"isolated_orch={iso_ver or self.active_wheel_version or 'unknown'} "
                    f"(active in planner env)"
                )
        elif self.matrix_case == "compatible":
            compat_level = "ok"
            compat_detail = (
                f"case=compatible; cli={self.active_cli_version} ({self.active_cli_path}); "
                f"wheel={self.active_wheel_version}"
            )
        elif self.matrix_case == "cli_only":
            compat_level = "warn"
            ext_path = self.external_cli.path if self.external_cli else ""
            compat_detail = (
                f"case=cli_only; external_cli={ext_ver} ({ext_path}); "
                f"wheel=missing (install academici-orch wheel; external CLI preserved)"
            )
        elif self.matrix_case == "incompatible":
            compat_level = "warn"
            env_ver = self.environment_wheel.version if self.environment_wheel is not None else None
            compat_detail = (
                f"case=incompatible; external_orch={ext_ver or env_ver or 'unknown'} "
                f"(outside {self.required_spec}, untouched); isolated_orch=not_installed"
            )
        else:
            compat_level = "warn"
            compat_detail = f"case=missing; external_orch=absent; isolated_orch=absent ({self.required_spec})"

        checks.append(
            OrchDoctorCheck(
                check_id="orch.compatibility",
                level=compat_level,
                detail=compat_detail,
                metadata={
                    "matrix_case": self.matrix_case,
                    "effective_mode": self.effective_mode,
                    "required_spec": self.required_spec,
                    "required_contract": self.required_contract,
                    "external_cli_version": ext_ver,
                    "external_cli_path": str(self.external_cli.path) if self.external_cli else None,
                    "environment_wheel_version": (
                        self.environment_wheel.version if self.environment_wheel else None
                    ),
                    "isolated_cli_version": iso_ver,
                    "isolated_wheel_version": (self.isolated_wheel.version if self.isolated_wheel else None),
                    "active_cli_version": self.active_cli_version,
                    "active_wheel_version": self.active_wheel_version,
                    "external_untouched": self.external_untouched,
                    "network_used": self.network_used,
                },
            )
        )
        return tuple(checks)


@dataclass(frozen=True, slots=True)
class OrchArtifactBundle:
    """Explicit offline/fetched artifact pair for installing compatible ``orch``."""

    version: str
    cli_binary: Path | bytes | None = None
    wheel_source: Path | None = None
    source_label: str = "local"


@dataclass(frozen=True, slots=True)
class OrchInstallResult:
    action: Literal["reused", "installed", "installed_wheel_only", "isolated"]
    report: OrchCompatibilityReport
    installed_cli_path: Path | None
    installed_wheel_dir: Path | None
    external_cli_untouched: bool
    network_used: bool


@dataclass(frozen=True, slots=True)
class OrchExecResult:
    exit_code: int
    stdout: str
    stderr: str
    cli_path: Path
    cli_version: str | None


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _is_executable_file(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and bool(info.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))


def _probe_cli_binary(path: Path, env: Mapping[str, str] | None = None) -> OrchCliInfo:
    if not _is_executable_file(path):
        return OrchCliInfo(path=path, version=None, compatible=False, reason="not_executable")
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            env=dict(env) if env is not None else None,
        )
    except (OSError, subprocess.SubprocessError):
        return OrchCliInfo(path=path, version=None, compatible=False, reason="exec_failed")
    if proc.returncode != 0:
        return OrchCliInfo(path=path, version=None, compatible=False, reason="nonzero_version_exit")
    raw = (proc.stdout or proc.stderr or "").strip()
    parsed = parse_semver(raw)
    if parsed is None:
        return OrchCliInfo(path=path, version=raw or None, compatible=False, reason="unparseable_version")
    version_str = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    compatible = is_version_compatible(version_str)
    reason = "ok" if compatible else f"version_outside_{ORCH_COMPATIBLE_SPEC}"
    return OrchCliInfo(path=path, version=version_str, compatible=compatible, reason=reason)


def _find_external_cli(
    path_env: str | None,
    *,
    exclude_root: Path,
    env: Mapping[str, str] | None = None,
) -> OrchCliInfo | None:
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    if not raw_path:
        return None
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        folder = Path(entry).expanduser()
        candidate = folder / "orch"
        if _is_relative_to(candidate, exclude_root):
            continue
        if _is_executable_file(candidate):
            return _probe_cli_binary(candidate, env=env)
    return None


def _extract_module_symbols(init_py: Path) -> tuple[set[str], str | None, str | None]:
    try:
        source = init_py.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(init_py))
    except (OSError, SyntaxError, UnicodeError):
        return set(), None, None
    defined: set[str] = set()
    version_val: str | None = None
    contract_val: str | None = None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defined.add(target.id)
                    if (
                        target.id == "__version__"
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        version_val = node.value.value
                    if (
                        target.id == "CONTRACT_VERSION"
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        contract_val = node.value.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    return defined, version_val, contract_val


def _dist_metadata_version(site_dir: Path) -> str | None:
    if not site_dir.is_dir():
        return None
    for child in sorted(site_dir.iterdir()):
        if not child.is_dir():
            continue
        if child.name.endswith(".dist-info") and child.name.startswith(_DIST_NAME_PREFIXES):
            metadata_file = child / "METADATA"
            if metadata_file.is_file():
                try:
                    for line in metadata_file.read_text(encoding="utf-8").splitlines():
                        if line.lower().startswith("version:"):
                            return line.split(":", 1)[1].strip()
                except (OSError, UnicodeError):
                    continue
    return None


def _wheel_requires_native_ext(site_dir: Path) -> bool:
    if not site_dir.is_dir():
        return False
    for child in sorted(site_dir.iterdir()):
        if (
            child.is_dir()
            and child.name.endswith(".dist-info")
            and child.name.startswith(_DIST_NAME_PREFIXES)
        ):
            wheel_file = child / "WHEEL"
            if wheel_file.is_file():
                try:
                    for line in wheel_file.read_text(encoding="utf-8").splitlines():
                        if line.lower().startswith("root-is-purelib:"):
                            return line.split(":", 1)[1].strip().lower() == "false"
                except (OSError, UnicodeError):
                    continue
    return False


def _has_native_extension(pkg_dir: Path) -> bool:
    if (pkg_dir / "_orch.py").is_file():
        return True
    return any(pkg_dir.glob("_orch*.so")) or any(pkg_dir.glob("_orch*.pyd"))


def _probe_wheel_in_dir(
    site_dir: Path,
    *,
    fallback_version: str | None = None,
) -> OrchWheelInfo | None:
    pkg_dir = site_dir / "orch_native"
    init_py = pkg_dir / "__init__.py"
    if not init_py.is_file():
        return None
    symbols, inline_version, contract_version = _extract_module_symbols(init_py)
    version_str = _dist_metadata_version(site_dir) or inline_version or fallback_version
    missing = tuple(sym for sym in REQUIRED_NATIVE_SYMBOLS if sym not in symbols)
    parsed = parse_semver(version_str)
    normalized_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}" if parsed is not None else version_str
    contract_ok = contract_version in (None, ORCH_CONTRACT_VERSION)
    native_ok = not _wheel_requires_native_ext(site_dir) or _has_native_extension(pkg_dir)
    compatible = (
        not missing
        and contract_ok
        and native_ok
        and normalized_ver is not None
        and is_version_compatible(normalized_ver)
    )
    if missing:
        reason = f"missing_symbols:{','.join(missing)}"
    elif not native_ok:
        reason = "missing_native_extension"
    elif not contract_ok:
        reason = f"contract_mismatch:{contract_version}"
    elif normalized_ver is None:
        reason = "missing_version"
    elif not is_version_compatible(normalized_ver):
        reason = f"version_outside_{ORCH_COMPATIBLE_SPEC}"
    else:
        reason = "ok"
    return OrchWheelInfo(
        version=normalized_ver,
        location=pkg_dir,
        compatible=compatible,
        missing_symbols=missing,
        contract_version=contract_version or ORCH_CONTRACT_VERSION,
        reason=reason,
    )


def _metadata_version_from_importlib(exclude_root: Path) -> str | None:
    try:
        dist = importlib.metadata.distribution("academici-orch")
    except importlib.metadata.PackageNotFoundError:
        return None
    try:
        dist_root = Path(str(dist.locate_file("")))
        if _is_relative_to(dist_root, exclude_root):
            return None
    except (OSError, TypeError, ValueError):
        pass
    return dist.version


def _probe_environment_wheel(
    python_path: Sequence[Path | str] | None,
    *,
    exclude_root: Path,
) -> OrchWheelInfo | None:
    if python_path is not None:
        dirs = [Path(entry).expanduser() for entry in python_path]
        dirs = [folder for folder in dirs if not _is_relative_to(folder, exclude_root)]
        fallback_ver = next(
            (ver for folder in dirs if (ver := _dist_metadata_version(folder)) is not None), None
        )
        for folder in dirs:
            if (info := _probe_wheel_in_dir(folder, fallback_version=fallback_ver)) is not None:
                return info
        return None

    sys_dirs = [Path(entry) for entry in sys.path if entry]
    sys_dirs = [folder for folder in sys_dirs if not _is_relative_to(folder, exclude_root)]
    fallback_ver = next(
        (ver for folder in sys_dirs if (ver := _dist_metadata_version(folder)) is not None),
        None,
    ) or _metadata_version_from_importlib(exclude_root)
    for folder in sys_dirs:
        if (info := _probe_wheel_in_dir(folder, fallback_version=fallback_ver)) is not None:
            return info

    try:
        mod = importlib.import_module("orch_native")
    except ModuleNotFoundError:
        return None
    mod_file = getattr(mod, "__file__", None)
    location = Path(mod_file).parent if isinstance(mod_file, str) else None
    if location is not None and _is_relative_to(location, exclude_root):
        return None
    try:
        dist_ver: str | None = importlib.metadata.version("academici-orch")
    except importlib.metadata.PackageNotFoundError:
        dist_ver = getattr(mod, "__version__", None)
    contract_val = getattr(mod, "CONTRACT_VERSION", None)
    missing = tuple(sym for sym in REQUIRED_NATIVE_SYMBOLS if not callable(getattr(mod, sym, None)))
    parsed = parse_semver(dist_ver if isinstance(dist_ver, str) else None)
    normalized_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}" if parsed is not None else dist_ver
    contract_ok = contract_val in (None, ORCH_CONTRACT_VERSION)
    compatible = (
        not missing
        and contract_ok
        and isinstance(normalized_ver, str)
        and is_version_compatible(normalized_ver)
    )
    reason = "ok" if compatible else "incompatible_runtime_wheel"
    return OrchWheelInfo(
        version=normalized_ver if isinstance(normalized_ver, str) else None,
        location=location,
        compatible=compatible,
        missing_symbols=missing,
        contract_version=str(contract_val) if contract_val is not None else ORCH_CONTRACT_VERSION,
        reason=reason,
    )


def _probe_isolated(
    state_dir: Path, env: Mapping[str, str] | None
) -> tuple[OrchCliInfo | None, OrchWheelInfo | None]:
    cli_path = _isolated_bin_dir(state_dir) / "orch"
    cli_info = _probe_cli_binary(cli_path, env=env) if cli_path.exists() else None
    wheel_info = _probe_wheel_in_dir(_isolated_site_dir(state_dir))
    return cli_info, wheel_info


def detect_orch_compatibility(
    *,
    state_dir: Path | None = None,
    path_env: str | None = None,
    python_path: Sequence[Path | str] | None = None,
    env: Mapping[str, str] | None = None,
) -> OrchCompatibilityReport:
    """Detect the active ``orch`` compatibility matrix case offline (zero network IO)."""
    effective_env = os.environ if env is None else env
    resolved_state = state_dir if state_dir is not None else default_state_dir(effective_env)
    effective_path = effective_env.get("PATH", "") if path_env is None else path_env
    iso_root = isolated_root(resolved_state)

    external_cli = _find_external_cli(effective_path, exclude_root=iso_root, env=effective_env)
    env_wheel = _probe_environment_wheel(python_path, exclude_root=iso_root)
    iso_cli, iso_wheel = _probe_isolated(resolved_state, effective_env)

    if external_cli is None and env_wheel is None:
        matrix_case: MatrixCase = "missing"
    elif (
        external_cli is not None
        and external_cli.compatible
        and env_wheel is not None
        and env_wheel.compatible
    ):
        matrix_case = "compatible"
    elif external_cli is not None and external_cli.compatible and env_wheel is None:
        matrix_case = "cli_only"
    else:
        matrix_case = "incompatible"

    if (
        iso_cli is not None
        and iso_cli.compatible
        and iso_wheel is not None
        and iso_wheel.compatible
        and matrix_case in {"incompatible", "missing"}
    ):
        effective_mode: EffectiveMode = "isolated"
        active_cli_path = iso_cli.path
        active_cli_version = iso_cli.version
        active_wheel_version = iso_wheel.version
        active_wheel_location = iso_wheel.location
    elif matrix_case == "compatible" and external_cli is not None and env_wheel is not None:
        effective_mode = "external"
        active_cli_path = external_cli.path
        active_cli_version = external_cli.version
        active_wheel_version = env_wheel.version
        active_wheel_location = env_wheel.location
    elif matrix_case == "cli_only" and external_cli is not None:
        if iso_wheel is not None and iso_wheel.compatible:
            effective_mode = "isolated"
            active_cli_path = external_cli.path
            active_cli_version = external_cli.version
            active_wheel_version = iso_wheel.version
            active_wheel_location = iso_wheel.location
        else:
            effective_mode = "cli_only"
            active_cli_path = external_cli.path
            active_cli_version = external_cli.version
            active_wheel_version = None
            active_wheel_location = None
    else:
        effective_mode = "unavailable"
        active_cli_path = None
        active_cli_version = None
        active_wheel_version = None
        active_wheel_location = None

    return OrchCompatibilityReport(
        matrix_case=matrix_case,
        effective_mode=effective_mode,
        required_spec=ORCH_COMPATIBLE_SPEC,
        required_contract=ORCH_CONTRACT_VERSION,
        external_cli=external_cli,
        environment_wheel=env_wheel,
        isolated_cli=iso_cli,
        isolated_wheel=iso_wheel,
        active_cli_path=active_cli_path,
        active_cli_version=active_cli_version,
        active_wheel_version=active_wheel_version,
        active_wheel_location=active_wheel_location,
        external_untouched=True,
        network_used=False,
    )


def _install_cli_binary(source: Path | bytes, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(source, Path):
        if not source.is_file():
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "orch CLI artifact source does not exist",
                details={"path": str(source)},
            )
        data = source.read_bytes()
    else:
        data = source
    atomic_write(target, data, mode=0o755)
    return target


def _clean_existing_wheel(site_dir: Path) -> None:
    target_pkg = site_dir / "orch_native"
    if target_pkg.exists():
        shutil.rmtree(target_pkg)
    if site_dir.is_dir():
        for item in site_dir.iterdir():
            if (
                item.is_dir()
                and item.name.endswith(".dist-info")
                and item.name.startswith(_DIST_NAME_PREFIXES)
            ):
                shutil.rmtree(item)


def _install_wheel(source: Path, site_dir: Path) -> Path:
    site_dir.mkdir(parents=True, exist_ok=True)
    if source.is_file() and source.suffix == ".whl":
        _clean_existing_wheel(site_dir)
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) > _WHEEL_MAX_ENTRIES:
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID,
                    "Wheel archive exceeds maximum entry count",
                    details={"entries": len(infos)},
                )
            total_bytes = 0
            for member in infos:
                if stat.S_ISLNK(member.external_attr >> 16):
                    raise ValidationFailed(
                        ErrorCode.CONFIG_INVALID,
                        f"Wheel archive contains forbidden symlink {member.filename!r}",
                    )
                if member.is_dir():
                    continue
                total_bytes += max(0, member.file_size)
                if total_bytes > _WHEEL_MAX_UNCOMPRESSED_BYTES:
                    raise ValidationFailed(
                        ErrorCode.CONFIG_INVALID,
                        "Wheel archive exceeds maximum uncompressed size",
                    )
                dest = safe_join(site_dir, member.filename)
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = archive.read(member.filename)
                if len(data) != member.file_size:
                    total_bytes += max(0, len(data) - member.file_size)
                    if total_bytes > _WHEEL_MAX_UNCOMPRESSED_BYTES:
                        raise ValidationFailed(
                            ErrorCode.CONFIG_INVALID,
                            "Wheel archive exceeds maximum uncompressed size",
                        )
                atomic_write(dest, data)
        return site_dir
    if source.is_dir() and (source / "orch_native").is_dir():
        _clean_existing_wheel(site_dir)
        shutil.copytree(source / "orch_native", site_dir / "orch_native")
        for item in source.iterdir():
            is_orch_dist = (
                item.is_dir()
                and item.name.endswith(".dist-info")
                and item.name.startswith(_DIST_NAME_PREFIXES)
            )
            if is_orch_dist:
                shutil.copytree(item, site_dir / item.name)
        return site_dir
    raise ValidationFailed(
        ErrorCode.CONFIG_INVALID,
        "Invalid academici-orch wheel source",
        details={"path": str(source)},
    )


def _validate_staged_bundle(
    artifact: OrchArtifactBundle,
    *,
    matrix_case: MatrixCase,
    env: Mapping[str, str],
) -> None:
    """Validate actual CLI binary and wheel artifacts in a staging dir before mutating targets."""
    expected_semver = parse_semver(artifact.version)
    if expected_semver is None or not is_version_compatible(artifact.version):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            f"Candidate orch version {artifact.version!r} is incompatible with {ORCH_COMPATIBLE_SPEC}",
            details={"version": artifact.version, "required_spec": ORCH_COMPATIBLE_SPEC},
        )
    expected_ver = f"{expected_semver[0]}.{expected_semver[1]}.{expected_semver[2]}"

    if matrix_case == "cli_only":
        if artifact.wheel_source is None:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Wheel artifact is required for cli_only case")
    elif matrix_case == "incompatible":
        if artifact.cli_binary is None or artifact.wheel_source is None:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Both CLI binary and wheel are required for isolated mode"
            )
    elif matrix_case == "missing" and (artifact.cli_binary is None or artifact.wheel_source is None):
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID, "Both CLI binary and wheel are required when orch is missing"
        )

    with tempfile.TemporaryDirectory(prefix="planner-orch-stage-") as tmp:
        stage = Path(tmp)
        if artifact.cli_binary is not None:
            staged_cli = _install_cli_binary(artifact.cli_binary, stage / "bin" / "orch")
            cli_info = _probe_cli_binary(staged_cli, env=env)
            if not cli_info.compatible or parse_semver(cli_info.version) != expected_semver:
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID,
                    f"Candidate orch CLI binary failed compatibility validation ({cli_info.reason})",
                    details={
                        "expected_version": expected_ver,
                        "actual_version": cli_info.version,
                        "reason": cli_info.reason,
                    },
                )
        if artifact.wheel_source is not None:
            try:
                staged_site = _install_wheel(artifact.wheel_source, stage / "site-packages")
            except (zipfile.BadZipFile, OSError) as exc:
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID,
                    "Candidate orch wheel archive is unreadable",
                    details={"path": str(artifact.wheel_source)},
                ) from exc
            wheel_info = _probe_wheel_in_dir(staged_site)
            if (
                wheel_info is None
                or not wheel_info.compatible
                or parse_semver(wheel_info.version) != expected_semver
            ):
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID,
                    "Candidate orch_native wheel failed compatibility validation",
                    details={
                        "expected_version": expected_ver,
                        "actual_version": wheel_info.version if wheel_info else None,
                        "reason": wheel_info.reason if wheel_info else "missing_orch_native",
                        "missing_symbols": list(wheel_info.missing_symbols) if wheel_info else [],
                    },
                )


def ensure_orch(  # noqa: PLR0912, PLR0913 -- explicit matrix installer without implicit globals
    *,
    state_dir: Path | None = None,
    path_env: str | None = None,
    python_path: Sequence[Path | str] | None = None,
    bin_dir: Path | None = None,
    python_site_dir: Path | None = None,
    bundle: OrchArtifactBundle | None = None,
    fetcher: Callable[[], OrchArtifactBundle] | None = None,
    allow_network: bool = False,
    env: Mapping[str, str] | None = None,
) -> OrchInstallResult:
    """Ensure compatible ``orch`` CLI and ``orch_native`` wheel for the detected matrix case.

    Network fetching via ``fetcher`` only occurs when ``allow_network=True`` is explicitly set
    and an artifact installation is actually required.
    """
    effective_env = os.environ if env is None else env
    resolved_state = state_dir if state_dir is not None else default_state_dir(effective_env)
    before = detect_orch_compatibility(
        state_dir=resolved_state, path_env=path_env, python_path=python_path, env=effective_env
    )

    if bundle is not None:
        _validate_staged_bundle(bundle, matrix_case=before.matrix_case, env=effective_env)

    if before.matrix_case == "compatible":
        return OrchInstallResult(
            action="reused",
            report=before,
            installed_cli_path=None,
            installed_wheel_dir=None,
            external_cli_untouched=True,
            network_used=False,
        )
    if before.effective_mode == "isolated" and bundle is None:
        return OrchInstallResult(
            action="isolated" if before.matrix_case == "incompatible" else "reused",
            report=before,
            installed_cli_path=before.active_cli_path if before.isolated_cli is not None else None,
            installed_wheel_dir=(
                before.isolated_wheel.location.parent
                if before.isolated_wheel and before.isolated_wheel.location
                else None
            ),
            external_cli_untouched=True,
            network_used=False,
        )

    network_used = False
    artifact = bundle
    if artifact is None:
        if not allow_network or fetcher is None:
            raise CapabilityUnavailable(
                ErrorCode.CAPABILITY_UNAVAILABLE,
                "Compatible orch installation requires explicit install (--allow-network or local bundle)",
                details={
                    "matrix_case": before.matrix_case,
                    "required_spec": ORCH_COMPATIBLE_SPEC,
                },
            )
        artifact = fetcher()
        network_used = True
        _validate_staged_bundle(artifact, matrix_case=before.matrix_case, env=effective_env)

    installed_cli: Path | None = None
    installed_wheel: Path | None = None
    updated_python_path = list(python_path) if python_path is not None else None
    updated_path_env = path_env

    if before.matrix_case == "cli_only":
        if artifact.wheel_source is None:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Wheel artifact is required for cli_only case")
        target_site = python_site_dir if python_site_dir is not None else _isolated_site_dir(resolved_state)
        installed_wheel = _install_wheel(artifact.wheel_source, target_site)
        if updated_python_path is not None and target_site not in updated_python_path:
            updated_python_path.insert(0, target_site)
        if python_site_dir is None:
            _write_isolated_manifest(resolved_state, before, artifact)
        action: Literal["reused", "installed", "installed_wheel_only", "isolated"] = "installed_wheel_only"
    elif before.matrix_case == "incompatible":
        if artifact.cli_binary is None or artifact.wheel_source is None:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Both CLI binary and wheel are required for isolated mode"
            )
        installed_cli = _install_cli_binary(artifact.cli_binary, _isolated_bin_dir(resolved_state) / "orch")
        installed_wheel = _install_wheel(artifact.wheel_source, _isolated_site_dir(resolved_state))
        _write_isolated_manifest(resolved_state, before, artifact)
        action = "isolated"
    else:  # missing
        if artifact.cli_binary is None or artifact.wheel_source is None:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Both CLI binary and wheel are required when orch is missing"
            )
        target_bin = (bin_dir if bin_dir is not None else _isolated_bin_dir(resolved_state)) / "orch"
        target_site = python_site_dir if python_site_dir is not None else _isolated_site_dir(resolved_state)
        installed_cli = _install_cli_binary(artifact.cli_binary, target_bin)
        installed_wheel = _install_wheel(artifact.wheel_source, target_site)
        if bin_dir is not None and updated_path_env is not None:
            updated_path_env = (
                f"{bin_dir}{os.pathsep}{updated_path_env}" if updated_path_env else str(bin_dir)
            )
        elif bin_dir is not None and updated_path_env is None:
            updated_path_env = str(bin_dir)
        if updated_python_path is not None and target_site not in updated_python_path:
            updated_python_path.insert(0, target_site)
        if bin_dir is None:
            _write_isolated_manifest(resolved_state, before, artifact)
        action = "installed"

    after = detect_orch_compatibility(
        state_dir=resolved_state,
        path_env=updated_path_env,
        python_path=updated_python_path,
        env=effective_env,
    )
    return OrchInstallResult(
        action=action,
        report=replace(after, external_untouched=True, network_used=network_used),
        installed_cli_path=installed_cli,
        installed_wheel_dir=installed_wheel,
        external_cli_untouched=True,
        network_used=network_used,
    )


def _write_isolated_manifest(
    state_dir: Path, before: OrchCompatibilityReport, artifact: OrchArtifactBundle
) -> None:
    manifest: dict[str, object] = {
        "schema": "urn:planner:orch-compat:isolated:v1",
        "isolated_version": artifact.version,
        "contract_version": ORCH_CONTRACT_VERSION,
        "external_cli_path": str(before.external_cli.path) if before.external_cli else None,
        "external_cli_version": before.external_cli.version if before.external_cli else None,
        "source": artifact.source_label,
        "created_at": datetime.now(UTC).isoformat(),
    }
    atomic_write(_isolated_manifest_path(state_dir), (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))


def activate_isolated_wheel(
    *,
    state_dir: Path | None = None,
    path_env: str | None = None,
    python_path: Sequence[Path | str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Prepend planner's isolated ``site-packages`` onto ``sys.path`` if isolated mode is active."""
    report = detect_orch_compatibility(
        state_dir=state_dir, path_env=path_env, python_path=python_path, env=env
    )
    if report.effective_mode == "isolated" and report.active_wheel_location is not None:
        site_dir = str(report.active_wheel_location.parent)
        if site_dir not in sys.path:
            sys.path.insert(0, site_dir)
        return report.active_wheel_location.parent
    return None


def remove_planner_orch(state_dir: Path) -> bool:
    """Remove planner's isolated ``orch`` environment without touching external ``orch``."""
    compat_dir = state_dir / "orch-compat"
    if not compat_dir.exists():
        return False
    shutil.rmtree(compat_dir)
    return True


def resolve_orch_cli(
    *,
    state_dir: Path | None = None,
    path_env: str | None = None,
    python_path: Sequence[Path | str] | None = None,
    env: Mapping[str, str] | None = None,
) -> OrchCliInfo:
    """Resolve the active compatible ``orch`` CLI binary without making network requests."""
    report = detect_orch_compatibility(
        state_dir=state_dir, path_env=path_env, python_path=python_path, env=env
    )
    if report.active_cli_path is not None:
        return OrchCliInfo(
            path=report.active_cli_path,
            version=report.active_cli_version,
            compatible=True,
            reason=f"active:{report.effective_mode}",
        )
    raise CapabilityUnavailable(
        ErrorCode.CAPABILITY_UNAVAILABLE,
        "No compatible orch CLI available; run `planner orch install` or install compatible orch",
        details={
            "matrix_case": report.matrix_case,
            "required_spec": ORCH_COMPATIBLE_SPEC,
            "external_version": report.external_cli.version if report.external_cli else None,
        },
    )


def run_orch_direct(
    args: Sequence[str],
    *,
    state_dir: Path | None = None,
    path_env: str | None = None,
    python_path: Sequence[Path | str] | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = 120.0,
) -> OrchExecResult:
    """Execute a one-off direct task through the resolved ``orch`` CLI without creating a plan."""
    if not args:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "orch invocation requires subcommand arguments")
    resolved = resolve_orch_cli(state_dir=state_dir, path_env=path_env, python_path=python_path, env=env)
    raw_env = os.environ if env is None else env
    proc_env = {k: v for k, v in raw_env.items() if _SECRET_ENV_RE.search(k) is None}
    if path_env is not None:
        proc_env["PATH"] = path_env
    try:
        proc = subprocess.run(
            [str(resolved.path), *args],
            cwd=str(cwd) if cwd is not None else None,
            env=proc_env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BackendUnavailable(
            ErrorCode.BACKEND_UNAVAILABLE,
            f"orch invocation timed out after {timeout_seconds}s",
            details={"reason": "orch_timeout"},
            retryable=True,
        ) from exc
    return OrchExecResult(
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        cli_path=resolved.path,
        cli_version=resolved.version,
    )
