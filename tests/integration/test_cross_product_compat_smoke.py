"""Fast cross-product compatibility, offline release bundle, skills bundle, and A/B/C memory smoke."""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.parser import Parser as EmailParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override
from uuid import UUID

import pytest

from planner.bootstrap import App, build_memory_app
from planner.entrypoints.api import create_app
from planner.entrypoints.cli import main as cli_main
from planner.kernel.actor import PrincipalKind
from planner.kernel.errors import NotFound, ValidationFailed
from planner.kernel.ids import PrincipalId, ProjectId, ScopeId, WorkspaceId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import Role
from planner.modules.access.domain.token import ApiToken, TokenId, TokenKind, generate_secret, hash_secret
from planner.modules.access.ports import MembershipRepository, PrincipalRepository, TokenRepository
from planner.modules.context.public import ContextManifestRepository, ManifestState
from planner.modules.execution.public import (
    AdhocRequestInput,
    AssignmentRepository,
    AttemptRepository,
    AttemptState,
    RunRepository,
    RunStatus,
    RunTaskRepository,
    TaskStatus,
    run_adhoc,
    schedule_ready_tasks,
)
from planner.modules.extensions.public import build_planner_skills_bundle
from planner.orch_compat import (
    REQUIRED_NATIVE_SYMBOLS,
    OrchArtifactBundle,
    detect_orch_compatibility,
    ensure_orch,
)
from planner.sdk import CreateProject, CreateWorkspace, ListProjects, RegisterHost, RegisterWorker, WhoAmI
from planner.sdk import connect as sdk_connect

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import verify_release_bundle as vrb  # noqa: E402

pytestmark = [pytest.mark.integration]

_PEPPER = b"test-compat-smoke-pepper-32byte!"
_PLANNER_SKILLS = ("grill-me", "research", "to-spec", "to-tickets")
_ORCH_SKILLS = ("research-method", "review-checklist", "security-review", "spec-review")


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 313) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


def _discover_sibling_repo(repo_name: str, env_var: str) -> Path:
    if explicit := os.environ.get(env_var):
        cand = Path(explicit).expanduser().resolve()
        if cand.is_dir():
            return cand
    roots: list[Path] = [_REPO_ROOT.parent]
    git_bin = shutil.which("git")
    if git_bin is not None:
        proc = subprocess.run(
            [git_bin, "rev-parse", "--git-common-dir"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = Path(proc.stdout.strip())
            if not common.is_absolute():
                common = (_REPO_ROOT / common).resolve()
            roots.append(common.resolve().parent.parent)
    roots.append(Path.home() / "projects" / "packages")
    for root in roots:
        cand = root / repo_name
        if cand.is_dir():
            return cand
    raise AssertionError(f"sibling repo {repo_name!r} not found (set {env_var})")


def _discover_orch_binary() -> Path:
    if explicit := os.environ.get("ORCH_BIN"):
        cand = Path(explicit).expanduser().resolve()
        if cand.is_file():
            return cand
    candidates: list[Path] = []
    if cargo_target := os.environ.get("CARGO_TARGET_DIR"):
        base = Path(cargo_target).expanduser()
        candidates.extend([base / "release" / "orch", base / "debug" / "orch"])
    state_target = (
        Path.home() / ".local" / "state" / "skm-package-split" / "skm-package-split-v1" / "cargo-target"
    )
    candidates.extend([state_target / "release" / "orch", state_target / "debug" / "orch"])
    orch_repo = _discover_sibling_repo("orch", "PLANNER_ORCH_REPO")
    candidates.extend([orch_repo / "target" / "release" / "orch", orch_repo / "target" / "debug" / "orch"])
    if on_path := shutil.which("orch"):
        candidates.append(Path(on_path))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise AssertionError("compiled orch binary not found (set ORCH_BIN or build orch-cli)")


def _uv_cache_dir() -> Path | None:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return None
    proc = subprocess.run(
        [uv_bin, "--color", "never", "cache", "dir"],
        capture_output=True,
        text=True,
        check=False,
        timeout=5.0,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    return None


def _discover_orch_native_site() -> Path:
    """Locate a directory containing the real compiled ``orch_native/_orch.abi3.so``."""
    if explicit := os.environ.get("ORCH_NATIVE_SITE"):
        cand = Path(explicit).expanduser().resolve()
        if (cand / "orch_native" / "__init__.py").is_file():
            return cand
    try:
        mod = importlib.import_module("orch_native")
        mod_file = getattr(mod, "__file__", None)
        if isinstance(mod_file, str):
            return Path(mod_file).resolve().parent.parent
    except ModuleNotFoundError:
        pass
    cache = _uv_cache_dir()
    if cache is not None:
        archive_root = cache / "archive-v0"
        if archive_root.is_dir():
            for dist_info in sorted(archive_root.glob("*/academici_orch-*.dist-info"), reverse=True):
                site_root = dist_info.parent
                pkg_dir = site_root / "orch_native"
                if (pkg_dir / "__init__.py").is_file() and list(pkg_dir.glob("_orch*.so")):
                    return site_root
    raise AssertionError("real compiled orch_native (academici-orch) not found in venv or uv cache")


def _ensure_real_orch_native() -> Path:
    site = _discover_orch_native_site()
    if str(site) not in sys.path:
        sys.path.insert(0, str(site))
    mod = importlib.import_module("orch_native")
    for sym in REQUIRED_NATIVE_SYMBOLS:
        assert callable(getattr(mod, sym, None)), f"orch_native missing {sym}"
    return site


def _is_clean_orch_manylinux_wheel(wheel_path: Path) -> bool:
    if "manylinux_" not in wheel_path.name or "x86_64" not in wheel_path.name:
        return False
    with zipfile.ZipFile(wheel_path, "r") as zf:
        return not any(vrb._is_bytecode_member(name) for name in zf.namelist())


def _is_clean_orch_site(site_dir: Path) -> bool:
    dist_infos = sorted(site_dir.glob("academici_orch-*.dist-info"))
    if len(dist_infos) != 1:
        return False
    dist_info = dist_infos[0]
    wheel_meta_path = dist_info / "WHEEL"
    record_path = dist_info / "RECORD"
    if not (wheel_meta_path.is_file() and record_path.is_file()):
        return False
    wheel_msg = EmailParser().parsestr(wheel_meta_path.read_text(encoding="utf-8"))
    tags = [str(item).strip() for item in wheel_msg.get_all("Tag", []) if str(item).strip()]
    if len(tags) != 1 or "manylinux_" not in tags[0] or "x86_64" not in tags[0]:
        return False
    record_rows = list(csv.reader(record_path.read_text(encoding="utf-8").splitlines()))
    return bool(record_rows) and not any(row and vrb._is_bytecode_member(row[0]) for row in record_rows)


def _stage_real_orch_abi3_wheel(out_dir: Path, site_dir: Path) -> Path:
    """Stage the original maturin-built ``academici-orch`` cp312-abi3 wheel with intact metadata & RECORD.

    Uses ``ORCH_WHEEL_PATH`` or an existing clean ``academici_orch-*.whl`` when present; otherwise
    reconstructs strictly from a clean maturin-built unpacked wheel archive in uv's cache, verifying
    every file digest recorded in its original ``RECORD`` and preserving original ``METADATA``,
    ``WHEEL`` tags, and SBOMs verbatim without rewriting platform tags or licenses.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    if explicit := os.environ.get("ORCH_WHEEL_PATH"):
        src_whl = Path(explicit).expanduser().resolve()
        assert src_whl.is_file(), f"ORCH_WHEEL_PATH does not exist: {src_whl}"
        dest = out_dir / src_whl.name
        shutil.copy2(src_whl, dest)
        return dest

    orch_repo = _discover_sibling_repo("orch", "PLANNER_ORCH_REPO")
    for pattern in (orch_repo / "target" / "wheels", orch_repo / "dist"):
        if pattern.is_dir():
            existing = [
                whl
                for whl in sorted(pattern.glob("academici_orch-*.whl"))
                if _is_clean_orch_manylinux_wheel(whl)
            ]
            if existing:
                dest = out_dir / existing[-1].name
                shutil.copy2(existing[-1], dest)
                return dest

    candidate_sites: list[Path] = [site_dir]
    cache = _uv_cache_dir()
    if cache is not None:
        archive_root = cache / "archive-v0"
        if archive_root.is_dir():
            for dist_info in sorted(archive_root.glob("*/academici_orch-*.dist-info"), reverse=True):
                if dist_info.parent not in candidate_sites:
                    candidate_sites.append(dist_info.parent)
    chosen_site = next((cand for cand in candidate_sites if _is_clean_orch_site(cand)), site_dir)

    dist_infos = sorted(chosen_site.glob("academici_orch-*.dist-info"))
    assert len(dist_infos) == 1, f"expected 1 academici_orch dist-info in {chosen_site}, got {dist_infos}"
    dist_info = dist_infos[0]
    metadata_path = dist_info / "METADATA"
    wheel_meta_path = dist_info / "WHEEL"
    record_path = dist_info / "RECORD"
    assert metadata_path.is_file(), f"original maturin METADATA missing in {dist_info}"
    assert wheel_meta_path.is_file(), f"original maturin WHEEL missing in {dist_info}"
    assert record_path.is_file(), f"original maturin RECORD missing in {dist_info}"

    meta_msg = EmailParser().parsestr(metadata_path.read_text(encoding="utf-8"))
    wheel_msg = EmailParser().parsestr(wheel_meta_path.read_text(encoding="utf-8"))
    meta_name = (meta_msg.get("Name") or "").strip()
    meta_version = (meta_msg.get("Version") or "").strip()
    tags = [str(item).strip() for item in wheel_msg.get_all("Tag", []) if str(item).strip()]
    assert meta_name == "academici-orch", f"unexpected METADATA Name: {meta_name!r}"
    assert meta_version, "missing Version in original METADATA"
    assert len(tags) == 1, f"expected single original WHEEL Tag, got {tags!r}"
    tag = tags[0]
    wheel_path = out_dir / f"academici_orch-{meta_version}-{tag}.whl"

    record_rows = list(csv.reader(record_path.read_text(encoding="utf-8").splitlines()))
    assert record_rows, f"original RECORD is empty in {dist_info}"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for row in record_rows:
            rel_path = row[0]
            expected_hash = row[1] if len(row) > 1 else ""
            expected_size = row[2] if len(row) > 2 else ""
            src_file = chosen_site / rel_path
            assert src_file.is_file(), f"RECORD member missing: {src_file}"
            raw_bytes = src_file.read_bytes()
            if expected_hash:
                algo, _, b64_digest = expected_hash.partition("=")
                assert algo == "sha256", f"unexpected RECORD digest algorithm: {expected_hash!r}"
                actual_b64 = (
                    base64.urlsafe_b64encode(hashlib.sha256(raw_bytes).digest()).decode("ascii").rstrip("=")
                )
                assert actual_b64 == b64_digest, (
                    f"RECORD digest mismatch for {rel_path!r}: expected {b64_digest}, got {actual_b64}"
                )
            if expected_size:
                assert int(expected_size) == len(raw_bytes), f"RECORD size mismatch for {rel_path!r}"
            zf.write(src_file, arcname=rel_path)
    return wheel_path


def _discover_orch_providers_rlib(orch_repo: Path) -> tuple[Path, Path]:
    """Locate compiled ``liborch_providers-*.rlib`` and its Cargo ``deps`` directory."""
    target_roots: list[Path] = []
    if cargo_target := os.environ.get("CARGO_TARGET_DIR"):
        target_roots.append(Path(cargo_target).expanduser())
    target_roots.append(
        Path.home() / ".local" / "state" / "skm-package-split" / "skm-package-split-v1" / "cargo-target"
    )
    target_roots.append(orch_repo / "target")
    for root in target_roots:
        for profile in ("debug", "release"):
            deps_dir = root / profile / "deps"
            if not deps_dir.is_dir():
                continue
            rlibs = sorted(
                deps_dir.glob("liborch_providers-*.rlib"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if rlibs:
                return rlibs[0], deps_dir
    raise AssertionError(
        "compiled liborch_providers-*.rlib not found (build orch workspace or set ORCH_SKILLS_BUNDLE_DIR)"
    )


def _export_real_orch_skills_bundle(
    orch_repo: Path, out_dir: Path, version: str = "0.1.0"
) -> tuple[Path, Path]:
    """Export ``orch-skills-bundle`` directly via ``orch_providers::build_orch_skills_bundle``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if explicit := os.environ.get("ORCH_SKILLS_BUNDLE_DIR"):
        src_dir = Path(explicit).expanduser().resolve()
        src_tar = src_dir / f"orch-skills-bundle-{version}.tar"
        src_manifest = src_dir / f"orch-skills-bundle-{version}.manifest.json"
        assert src_tar.is_file(), f"ORCH_SKILLS_BUNDLE_DIR missing archive: {src_tar}"
        assert src_manifest.is_file(), f"ORCH_SKILLS_BUNDLE_DIR missing manifest: {src_manifest}"
        dst_tar = out_dir / src_tar.name
        dst_manifest = out_dir / src_manifest.name
        shutil.copy2(src_tar, dst_tar)
        shutil.copy2(src_manifest, dst_manifest)
        return dst_tar, dst_manifest

    rlib_path, deps_dir = _discover_orch_providers_rlib(orch_repo)
    rustc_bin = shutil.which("rustc")
    assert rustc_bin is not None, "rustc required to invoke canonical orch_providers exporter"
    with tempfile.TemporaryDirectory(prefix="orch-bundle-exporter-") as td:
        td_path = Path(td)
        src_rs = td_path / "export_orch_skills_bundle.rs"
        src_rs.write_text(
            "use std::path::PathBuf;\n"
            "fn main() {\n"
            '    let out_dir = PathBuf::from(std::env::args().nth(1).expect("out_dir"));\n'
            '    let version = std::env::args().nth(2).expect("version");\n'
            '    let resources = orch_providers::load_builtin_resources().expect("load_builtin_resources");\n'
            "    let bundle = orch_providers::build_orch_skills_bundle(&resources, &version)\n"
            '        .expect("build");\n'
            '    let paths = orch_providers::write_orch_skills_bundle(&bundle, &out_dir).expect("write");\n'
            '    let raw = std::fs::read(&paths.archive_path).expect("read archive");\n'
            '    orch_providers::verify_orch_skills_bundle(&raw, &bundle.manifest).expect("verify");\n'
            '    println!("{}", paths.archive_path.display());\n'
            '    println!("{}", paths.manifest_path.display());\n'
            "}\n",
            encoding="utf-8",
        )
        exporter_bin = td_path / "export_orch_skills_bundle"
        compile_proc = subprocess.run(
            [
                rustc_bin,
                "--edition=2024",
                str(src_rs),
                "-o",
                str(exporter_bin),
                "--extern",
                f"orch_providers={rlib_path}",
                "-L",
                f"dependency={deps_dir}",
            ],
            cwd=orch_repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert compile_proc.returncode == 0, (
            f"failed compiling orch_providers exporter: {compile_proc.stderr}"
        )
        run_proc = subprocess.run(
            [str(exporter_bin), str(out_dir), version],
            cwd=orch_repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert run_proc.returncode == 0, f"failed running orch_providers exporter: {run_proc.stderr}"

    archive_path = out_dir / f"orch-skills-bundle-{version}.tar"
    manifest_path = out_dir / f"orch-skills-bundle-{version}.manifest.json"
    assert archive_path.is_file()
    assert manifest_path.is_file()
    return archive_path, manifest_path


def _uv_build_wheel_offline(repo_dir: Path, out_dir: Path) -> Path:
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, "uv is required"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    env["UV_OFFLINE"] = "1"
    env["UV_PYTHON_DOWNLOADS"] = "never"
    staging = out_dir.parent / f".stage-{repo_dir.name}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [uv_bin, "build", "--wheel", "--offline", "--out-dir", str(staging)],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"uv build failed in {repo_dir}: {proc.stderr}"
        built = list(staging.glob("*.whl"))
        assert len(built) == 1, f"expected 1 wheel from {repo_dir}, got {built}"
        dest = out_dir / built[0].name
        shutil.copy2(built[0], dest)
        return dest
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _write_synthetic_wheel(
    out_dir: Path,
    *,
    filename: str,
    meta_name: str,
    meta_version: str = "0.1.0",
    license_expr: str = "MIT",
    requires_dist: tuple[str, ...] = (),
    pkg_name: str = "dummy_pkg",
    wheel_tag: str = "py3-none-any",
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / filename
    dist_info = f"{meta_name.replace('-', '_')}-{meta_version}.dist-info"
    req_lines = "".join(f"Requires-Dist: {req}\n" for req in requires_dist)
    metadata = (
        "Metadata-Version: 2.3\n"
        f"Name: {meta_name}\n"
        f"Version: {meta_version}\n"
        f"License-Expression: {license_expr}\n"
        f"{req_lines}"
    )
    root_pure = "true" if wheel_tag == "py3-none-any" else "false"
    wheel_meta = f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: {root_pure}\nTag: {wheel_tag}\n"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{pkg_name}/__init__.py", f'__version__ = "{meta_version}"\n')
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(f"{dist_info}/WHEEL", wheel_meta)
        zf.writestr(f"{dist_info}/RECORD", "")
    return wheel_path


@contextmanager
def _local_simple_index(wheels_by_pkg: dict[str, list[Path]]) -> Generator[tuple[str, list[str]]]:
    """Serve a minimal PEP 503 Simple Repository over loopback HTTP for external-index negative tests."""
    request_log: list[str] = []
    wheel_map: dict[str, Path] = {}
    norm_packages: dict[str, list[Path]] = {}
    for pkg, paths in wheels_by_pkg.items():
        norm = vrb.normalize_dist_name(pkg)
        norm_packages[norm] = list(paths)
        for path in paths:
            wheel_map[path.name] = path

    class _SimpleHandler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _serve(self, *, send_body: bool) -> None:
            request_log.append(f"{self.command} {self.path}")
            path = self.path.split("?", 1)[0]
            if path in {"/simple", "/simple/"}:
                links = "".join(f'<a href="{name}/">{name}</a><br>' for name in sorted(norm_packages))
                body = f"<!DOCTYPE html><html><body>{links}</body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if send_body:
                    self.wfile.write(body)
                return
            if path.startswith("/simple/"):
                pkg_slug = vrb.normalize_dist_name(path.removeprefix("/simple/").strip("/"))
                pkg_wheels = norm_packages.get(pkg_slug)
                if pkg_wheels is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                links = "".join(
                    f'<a href="/wheels/{p.name}#sha256={vrb.compute_sha256_file(p)}">{p.name}</a><br>'
                    for p in pkg_wheels
                )
                body = f"<!DOCTYPE html><html><body>{links}</body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if send_body:
                    self.wfile.write(body)
                return
            if path.startswith("/wheels/"):
                name = path.removeprefix("/wheels/")
                target = wheel_map.get(name)
                if target is None or not target.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if send_body:
                    self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:
            self._serve(send_body=True)

        def do_HEAD(self) -> None:
            self._serve(send_body=False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SimpleHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/simple/", request_log
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@contextmanager
def _live_planner_server(
    app: App,
    *,
    settings: dict[str, Any] | None = None,
) -> Generator[tuple[str, str]]:
    """Run ``create_app(app)`` over real loopback HTTP; yields ``(base_url, api_url)``."""
    asgi_holder: list[Any] = []

    class _Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _handle(self) -> None:
            length_hdr = self.headers.get("Content-Length")
            req_body = self.rfile.read(int(length_hdr)) if length_hdr else b""
            path_part, _, query_part = self.path.partition("?")
            raw_headers = [
                (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in self.headers.items()
            ]
            scope: dict[str, Any] = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": self.command,
                "scheme": "http",
                "path": path_part,
                "raw_path": path_part.encode("ascii"),
                "query_string": query_part.encode("latin-1"),
                "headers": raw_headers,
                "client": self.client_address,
                "server": self.server.server_address,
            }
            sent = False
            status_holder = [500]
            resp_headers: list[tuple[str, str]] = []
            chunks: list[bytes] = []

            async def receive() -> dict[str, Any]:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": req_body, "more_body": False}
                await asyncio.sleep(0.01)
                return {"type": "http.disconnect"}

            async def send(message: dict[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    status_holder[0] = int(message["status"])
                    for hk, hv in message.get("headers", ()):
                        resp_headers.append((hk.decode("latin-1"), hv.decode("latin-1")))
                elif message["type"] == "http.response.body":
                    chunk = message.get("body", b"")
                    if chunk:
                        chunks.append(bytes(chunk))

            asyncio.run(asgi_holder[0](scope, receive, send))
            body_bytes = b"".join(chunks)
            self.send_response(status_holder[0])
            for hk, hv in resp_headers:
                if hk.lower() in {"transfer-encoding", "content-length"}:
                    continue
                self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(body_bytes)))
            self.end_headers()
            if body_bytes:
                self.wfile.write(body_bytes)

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def do_PATCH(self) -> None:
            self._handle()

        def do_DELETE(self) -> None:
            self._handle()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    effective_settings: dict[str, Any] = {"api.bind": f"127.0.0.1:{port}"}
    if settings:
        effective_settings.update(settings)
    asgi_holder.append(create_app(app, settings=effective_settings))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        yield base_url, f"{base_url}/api/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _seed_owner(app: App) -> tuple[PrincipalId, str]:
    now = app.clock.now()
    owner_id = PrincipalId(app.ids.new_id())
    token_id = TokenId(app.ids.new_id())
    secret = generate_secret(_StaticEntropy(41).bytes)
    secret_str = str(secret)
    secret_hash = hash_secret(secret, pepper=_PEPPER)
    meta = RequestMeta("seed-owner", Surface.BACKGROUND, None, now)
    with app.uow_factory(meta, readonly=False) as uow:
        scopes = uow.repo(ScopeRegistry)
        try:
            scopes.get(ScopeId(app.instance_id))
        except NotFound:
            scopes.create(ScopeId(app.instance_id), ScopeKind.INSTANCE, parent=None, workspace_id=None)
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="Compat Owner",
                state=PrincipalState.ACTIVE,
                created_at=now,
                created_by=None,
                row_version=1,
            )
        )
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=ScopeId(app.instance_id),
                principal_id=owner_id,
                role=Role.OWNER,
                granted_at=now,
                granted_by=None,
            )
        )
        uow.repo(TokenRepository).add(
            ApiToken(
                id=token_id,
                principal_id=owner_id,
                name="owner-pat",
                kind=TokenKind.PERSONAL,
                prefix=secret.prefix,
                secret_hash=secret_hash,
                scope_id=None,
                permissions=None,
                expires_at=now + timedelta(days=30),
                last_used_at=None,
                revoked_at=None,
                revoked_by=None,
                created_at=now,
                created_by=owner_id,
                assignment_id=None,
                step_id=None,
                superseded_by=None,
            )
        )
        uow.commit()
    return owner_id, secret_str


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}
        finally:
            exc.close()


def _build_pythonless_bin_dir(target_dir: Path) -> Path:
    """Create a minimal POSIX tool directory containing zero Python/planner/skills/skm executables."""
    target_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("sh", "cat", "rm", "mkdir", "touch", "echo", "printf", "test"):
        resolved = shutil.which(tool)
        if resolved is not None:
            dest = target_dir / tool
            if not dest.exists():
                dest.symlink_to(resolved)
    return target_dir


# ---------------------------------------------------------------------------
# 1. Offline release bundle contract (D-01, D-02, D-03, SHA256SUMS, --no-index)
# ---------------------------------------------------------------------------


def test_offline_release_bundle_d01_sha256sums_and_no_index_without_rust(tmp_path: Path) -> None:
    """Verify full 4-product offline release bundle, SHA256SUMS, and rustless --no-index install."""
    ai_core_repo = _discover_sibling_repo("ai-core", "PLANNER_AI_CORE_REPO")
    skills_repo = _discover_sibling_repo("skills", "PLANNER_SKILLS_REPO")
    orch_repo = _discover_sibling_repo("orch", "PLANNER_ORCH_REPO")
    orch_bin = _discover_orch_binary()
    orch_site = _discover_orch_native_site()

    release_dir = tmp_path / "release-v0.1.0"
    release_dir.mkdir()

    # Build/stage real wheels for all 4 prefixed products + real orch ELF64 binary + 2 skill bundles
    _uv_build_wheel_offline(ai_core_repo, release_dir)
    _uv_build_wheel_offline(skills_repo, release_dir)
    _uv_build_wheel_offline(_REPO_ROOT, release_dir)
    orch_whl = _stage_real_orch_abi3_wheel(release_dir, orch_site)
    assert "manylinux_" in orch_whl.name
    assert "x86_64" in orch_whl.name

    staged_orch = release_dir / "orch-0.1.0-linux-x86_64"
    shutil.copy2(orch_bin, staged_orch)
    staged_orch.chmod(0o755)

    build_planner_skills_bundle(release_dir, bundle_version="0.1.0")
    orch_archive, _orch_manifest = _export_real_orch_skills_bundle(orch_repo, release_dir, version="0.1.0")
    assert orch_archive.stat().st_size == 12288

    sums_text = vrb.generate_sha256sums(release_dir)
    (release_dir / "SHA256SUMS").write_text(sums_text, encoding="utf-8")

    # Verify via CLI subprocess with RELATIVE paths (N1) AND offline --no-index --find-links without Rust
    rel_cli_proc = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "verify_release_bundle.py"),
            "--release-dir",
            release_dir.name,
            "--require-product",
            "ai-core",
            "--require-product",
            "orch",
            "--require-product",
            "planner",
            "--require-product",
            "skills",
            "--require-elf",
            "--install-venv",
            ".venv-rel-check",
            "--install-dist",
            "academici-skills==0.1.0",
            "--install-dist",
            "academici-orch==0.1.0",
            "--no-deps",
            "--expect-import",
            "skills",
            "--expect-import",
            "orch_native",
            "--json",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel_cli_proc.returncode == 0, rel_cli_proc.stdout + rel_cli_proc.stderr
    rel_payload = json.loads(rel_cli_proc.stdout)

    # Verify via CLI subprocess with ABSOLUTE paths -> identical verified artifact counts
    target_venv = tmp_path / "clean-offline-venv"
    cli_proc = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "verify_release_bundle.py"),
            "--release-dir",
            str(release_dir),
            "--require-product",
            "ai-core",
            "--require-product",
            "orch",
            "--require-product",
            "planner",
            "--require-product",
            "skills",
            "--require-elf",
            "--install-venv",
            str(target_venv),
            "--install-dist",
            "academici-skills==0.1.0",
            "--install-dist",
            "academici-orch==0.1.0",
            "--no-deps",
            "--expect-import",
            "skills",
            "--expect-import",
            "orch_native",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode == 0, cli_proc.stdout + cli_proc.stderr
    payload = json.loads(cli_proc.stdout)
    assert payload["ok"] is True
    assert rel_payload["release"]["verified_entries"] == payload["release"]["verified_entries"] == 9
    assert len(payload["release"]["wheels"]) == 4
    orch_wheel_entries = [w for w in payload["release"]["wheels"] if w["product"] == "orch"]
    assert len(orch_wheel_entries) == 1
    assert orch_wheel_entries[0]["license"] == "MIT OR Apache-2.0"
    assert orch_wheel_entries[0]["platform_tag"].startswith("manylinux_")
    assert orch_wheel_entries[0]["platform_tag"].endswith("_x86_64")
    assert len(payload["release"]["binaries"]) == 1
    assert payload["release"]["binaries"][0]["is_elf_x86_64"] is True
    assert {b["bundle_id"] for b in payload["release"]["skill_bundles"]} == {
        "planner-skills-bundle",
        "orch-skills-bundle",
    }
    assert payload["offline_install"]["rustc_on_path"] is False
    assert payload["offline_install"]["cargo_on_path"] is False

    # Prove real Rust PyO3 cp312-abi3 executes cleanly inside the isolated venv outside all checkouts
    probe = subprocess.run(
        [
            str(target_venv / "bin" / "python"),
            "-I",
            "-c",
            "import orch_native; print(orch_native.estimate_tokens('offline abi3 release check'))",
        ],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": vrb.build_rustless_path()},
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert int(probe.stdout.strip()) >= 1


# ---------------------------------------------------------------------------
# 2. Negative checks: tampered SHA-256, PyPI confusion / external index, protocol mismatch
# ---------------------------------------------------------------------------


def test_negative_tampered_sha256_pypi_confusion_and_incompatible_worker_protocol(  # noqa: PLR0915
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject tampered SHA-256, unlisted/direct wheels, external index, bad tags, and worker mismatch."""
    # A. Tampered SHA-256 on wheel and on skill bundle archive
    tamper_dir = tmp_path / "tampered-release"
    whl = _write_synthetic_wheel(
        tamper_dir,
        filename="academici_skills-0.1.0-py3-none-any.whl",
        meta_name="academici-skills",
        license_expr="MIT",
        pkg_name="skills",
    )
    (tamper_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(tamper_dir), encoding="utf-8")
    # Valid before tamper
    assert vrb.verify_release_directory(tamper_dir).verified_entries == 1
    # Flip trailing byte -> rejected by both API and CLI
    raw = bytearray(whl.read_bytes())
    raw[-1] ^= 0xFF
    whl.write_bytes(bytes(raw))
    with pytest.raises(vrb.Sha256VerificationError):
        vrb.verify_release_directory(tamper_dir)
    cli_fail = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "verify_release_bundle.py"),
            "--release-dir",
            str(tamper_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_fail.returncode == 1
    assert json.loads(cli_fail.stdout)["code"] == "SHA256_VERIFICATION_FAILED"

    # A2 (M1). Installation MUST be restricted to SHA256SUMS-verified wheels (unlisted & direct refs rejected)
    multi_ver_dir = tmp_path / "multi-version-release"
    _write_synthetic_wheel(
        multi_ver_dir,
        filename="academici_skills-0.1.0-py3-none-any.whl",
        meta_name="academici-skills",
        meta_version="0.1.0",
        license_expr="MIT",
        pkg_name="skills",
    )
    unlisted_whl = _write_synthetic_wheel(
        multi_ver_dir,
        filename="academici_skills-0.1.1-py3-none-any.whl",
        meta_name="academici-skills",
        meta_version="0.1.1",
        license_expr="MIT",
        pkg_name="skills",
    )
    # SHA256SUMS lists ONLY 0.1.0 (0.1.1 is physically present in release_dir but unlisted)
    (multi_ver_dir / "SHA256SUMS").write_text(
        vrb.generate_sha256sums(multi_ver_dir, ["academici_skills-0.1.0-py3-none-any.whl"]),
        encoding="utf-8",
    )
    with pytest.raises(vrb.OfflineInstallError) as unlisted_api_exc:
        vrb.verify_offline_wheel_install(
            multi_ver_dir,
            distributions=("academici-skills==0.1.1",),
            target_venv=tmp_path / "venv-unlisted-api",
            no_deps=True,
        )
    assert "0.1.1" in str(unlisted_api_exc.value)
    cli_unlisted = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "verify_release_bundle.py"),
            "--release-dir",
            str(multi_ver_dir),
            "--allow-unlisted",
            "--install-venv",
            str(tmp_path / "venv-unlisted-cli"),
            "--install-dist",
            "academici-skills==0.1.1",
            "--no-deps",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_unlisted.returncode == 1
    assert json.loads(cli_unlisted.stdout)["code"] == "OFFLINE_INSTALL_FAILED"

    # Direct file:// wheel reference rejected by both API and CLI
    direct_ref = f"academici-skills @ {unlisted_whl.as_uri()}"
    with pytest.raises(vrb.DependencyConfusionError):
        vrb.verify_offline_wheel_install(
            multi_ver_dir,
            distributions=(direct_ref,),
            target_venv=tmp_path / "venv-direct-api",
            no_deps=True,
        )
    cli_direct = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "verify_release_bundle.py"),
            "--release-dir",
            str(multi_ver_dir),
            "--allow-unlisted",
            "--install-venv",
            str(tmp_path / "venv-direct-cli"),
            "--install-dist",
            direct_ref,
            "--no-deps",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_direct.returncode == 1
    assert json.loads(cli_direct.stdout)["code"] == "DEPENDENCY_CONFUSION_REJECTED"

    # Once 0.1.1 is legitimately recorded in SHA256SUMS, installation succeeds via API and CLI
    (multi_ver_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(multi_ver_dir), encoding="utf-8")
    ok_install = vrb.verify_offline_wheel_install(
        multi_ver_dir,
        distributions=("academici-skills==0.1.1",),
        target_venv=tmp_path / "venv-listed-api",
        expected_imports=("skills",),
        no_deps=True,
    )
    assert ok_install.verified_imports == ("skills",)

    # A3 (M3). Platform & WHEEL tag checks reject macOS x86_64 and filename-vs-WHEEL tag contradiction
    macos_dir = tmp_path / "macos-orch"
    _write_synthetic_wheel(
        macos_dir,
        filename="academici_orch-0.1.0-cp312-abi3-macosx_10_12_x86_64.whl",
        meta_name="academici-orch",
        license_expr="MIT OR Apache-2.0",
        pkg_name="orch_native",
        wheel_tag="cp312-abi3-macosx_10_12_x86_64",
    )
    (macos_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(macos_dir), encoding="utf-8")
    with pytest.raises(vrb.ArtifactMetadataError):
        vrb.verify_release_directory(macos_dir, check_abi3=True)

    mismatch_tag_dir = tmp_path / "mismatch-tag-orch"
    _write_synthetic_wheel(
        mismatch_tag_dir,
        filename="academici_orch-0.1.0-cp312-abi3-manylinux_2_17_x86_64.whl",
        meta_name="academici-orch",
        license_expr="MIT OR Apache-2.0",
        pkg_name="orch_native",
        wheel_tag="cp312-abi3-manylinux_2_34_x86_64",
    )
    (mismatch_tag_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(mismatch_tag_dir), encoding="utf-8")
    with pytest.raises(vrb.ArtifactMetadataError):
        vrb.verify_release_directory(mismatch_tag_dir, check_abi3=True)

    # B. Dependency Confusion: unprefixed wheel, disguised METADATA Name, unprefixed/direct Requires-Dist
    for unprefixed in ("ai-core", "orch", "planner", "skills"):
        with pytest.raises(vrb.DependencyConfusionError):
            vrb.validate_distribution_name(unprefixed)

    unprefixed_dir = tmp_path / "unprefixed-wheel"
    _write_synthetic_wheel(
        unprefixed_dir,
        filename="orch-0.1.0-py3-none-any.whl",
        meta_name="orch",
        license_expr="MIT OR Apache-2.0",
    )
    (unprefixed_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(unprefixed_dir), encoding="utf-8")
    with pytest.raises(vrb.DependencyConfusionError):
        vrb.verify_release_directory(unprefixed_dir, check_abi3=False)

    disguised_dir = tmp_path / "disguised-wheel"
    _write_synthetic_wheel(
        disguised_dir,
        filename="academici_planner-0.1.0-py3-none-any.whl",
        meta_name="planner",
        license_expr="MIT",
    )
    (disguised_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(disguised_dir), encoding="utf-8")
    with pytest.raises(vrb.DependencyConfusionError):
        vrb.verify_release_directory(disguised_dir)

    bad_dep_dir = tmp_path / "unprefixed-dep"
    _write_synthetic_wheel(
        bad_dep_dir,
        filename="academici_planner-0.1.0-py3-none-any.whl",
        meta_name="academici-planner",
        license_expr="MIT",
        requires_dist=("orch>=0.1.0",),
    )
    (bad_dep_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(bad_dep_dir), encoding="utf-8")
    with pytest.raises(vrb.DependencyConfusionError):
        vrb.verify_release_directory(bad_dep_dir)

    direct_dep_dir = tmp_path / "direct-url-dep"
    _write_synthetic_wheel(
        direct_dep_dir,
        filename="academici_planner-0.1.0-py3-none-any.whl",
        meta_name="academici-planner",
        license_expr="MIT",
        requires_dist=("academici-orch @ file:///tmp/unverified.whl",),
    )
    (direct_dep_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(direct_dep_dir), encoding="utf-8")
    with pytest.raises(vrb.DependencyConfusionError):
        vrb.verify_release_directory(direct_dep_dir)

    # C (M2). Controlled local PEP 503 index with positive control + real verify_offline_wheel_install path
    ext_wheels_dir = tmp_path / "external-index-wheels"
    ext_orch_whl = _write_synthetic_wheel(
        ext_wheels_dir,
        filename="orch-9.9.9-py3-none-any.whl",
        meta_name="orch",
        meta_version="9.9.9",
        license_expr="MIT",
        pkg_name="evil_orch",
    )
    ext_skills_whl = _write_synthetic_wheel(
        ext_wheels_dir,
        filename="academici_skills-0.9.9-py3-none-any.whl",
        meta_name="academici-skills",
        meta_version="0.9.9",
        license_expr="MIT",
        pkg_name="skills",
    )
    uv_bin = shutil.which("uv")
    assert uv_bin is not None
    with _local_simple_index({"orch": [ext_orch_whl], "academici-skills": [ext_skills_whl]}) as (
        index_url,
        index_hits,
    ):
        # Positive control: external index genuinely serves both packages when index access is enabled
        ctrl_venv = tmp_path / "control-online-venv"
        ctrl_env = {
            "HOME": str(tmp_path),
            "PATH": vrb.build_rustless_path(),
            "UV_CACHE_DIR": str(tmp_path / "ctrl-uv-cache"),
            "UV_PYTHON_DOWNLOADS": "never",
        }
        subprocess.run([uv_bin, "venv", "--python", sys.executable, str(ctrl_venv)], env=ctrl_env, check=True)
        ctrl_install = subprocess.run(
            [
                uv_bin,
                "pip",
                "install",
                "--python",
                str(ctrl_venv / "bin" / "python"),
                "--default-index",
                index_url,
                "--no-cache",
                "orch==9.9.9",
                "academici-skills==0.9.9",
            ],
            env=ctrl_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ctrl_install.returncode == 0, ctrl_install.stderr
        assert any("/simple/orch/" in hit for hit in index_hits)
        assert any("/simple/academici-skills/" in hit for hit in index_hits)

        # Now clear hit log and point ambient index env vars at the controlled external index
        index_hits.clear()
        monkeypatch.setenv("UV_DEFAULT_INDEX", index_url)
        monkeypatch.setenv("UV_INDEX_URL", index_url)
        monkeypatch.setenv("PIP_INDEX_URL", index_url)

        local_only_dir = tmp_path / "local-verified-only"
        _write_synthetic_wheel(
            local_only_dir,
            filename="academici_skills-0.1.0-py3-none-any.whl",
            meta_name="academici-skills",
            meta_version="0.1.0",
            license_expr="MIT",
            pkg_name="skills",
        )
        (local_only_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(local_only_dir), encoding="utf-8")

        # 1. Unprefixed package rejected before any index lookup
        with pytest.raises(vrb.DependencyConfusionError):
            vrb.verify_offline_wheel_install(
                local_only_dir,
                distributions=("orch==9.9.9",),
                target_venv=tmp_path / "venv-ext-unprefixed",
                no_deps=True,
            )
        assert index_hits == []

        # 2. Version hosted ONLY on external index fails with specific resolution error and 0 external hits
        with pytest.raises(vrb.OfflineInstallError) as ext_missing_exc:
            vrb.verify_offline_wheel_install(
                local_only_dir,
                distributions=("academici-skills==0.9.9",),
                target_venv=tmp_path / "venv-ext-missing",
                no_deps=True,
            )
        err_lower = str(ext_missing_exc.value).lower()
        assert "0.9.9" in err_lower, f"expected missing version in error, got: {ext_missing_exc.value}"
        assert (
            "no solution found" in err_lower or "was not found" in err_lower or "no version" in err_lower
        ), f"expected specific package resolution failure, got: {ext_missing_exc.value}"
        assert index_hits == [], f"offline installer must never query external index: {index_hits}"

        # 3. Unpinned >=0.1.0 selects ONLY verified local 0.1.0 wheel (NOT 0.9.9 from external index)
        pinned_venv = tmp_path / "venv-ext-local-preferred"
        vrb.verify_offline_wheel_install(
            local_only_dir,
            distributions=("academici-skills>=0.1.0",),
            target_venv=pinned_venv,
            expected_imports=("skills",),
            no_deps=True,
        )
        assert index_hits == [], f"offline installer must never query external index: {index_hits}"
        ver_probe = subprocess.run(
            [str(pinned_venv / "bin" / "python"), "-I", "-c", "import skills; print(skills.__version__)"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert ver_probe.stdout.strip() == "0.1.0"

    # D (B1). Incompatible orch worker protocol / client version rejected explicitly
    with pytest.raises(vrb.ProtocolVersionError):
        vrb.check_worker_protocol_version("0.0.1")
    with pytest.raises(vrb.ProtocolVersionError):
        vrb.check_worker_protocol_version("0.2.0")
    with pytest.raises(vrb.ProtocolVersionError):
        vrb.check_worker_protocol_version("2.0.0")

    # Planner HTTP API rejects outdated Planner-Client-Version AND real ClaimAssignmentRequest worker_version
    _ensure_real_orch_native()
    clock = _MutableClock(datetime(2026, 12, 16, 1, 0, 0, tzinfo=UTC))
    app = build_memory_app(clock=clock, entropy=_StaticEntropy(55), pepper=_PEPPER)
    owner_id, owner_token = _seed_owner(app)
    try:
        with _live_planner_server(app, settings={"api.min_client_version": "0.1.0"}) as (_base, api_url):
            status_old, body_old = _http_json(
                f"{api_url}/whoami",
                method="GET",
                headers={
                    "Authorization": f"Bearer {owner_token}",
                    "Planner-Client-Version": "0.0.9",
                },
            )
            assert status_old == 426
            assert body_old["code"] == "CLIENT_TOO_OLD"

            status_bad, body_bad = _http_json(
                f"{api_url}/whoami",
                method="GET",
                headers={
                    "Authorization": f"Bearer {owner_token}",
                    "Planner-Client-Version": "not-semver",
                },
            )
            assert status_bad == 422
            assert body_bad["code"] == "SCHEMA_INVALID"

            # Seed workspace, project, host, worker token, and ONE ready task for canonical Rust claim checks
            owner_hdr = {"Authorization": f"Bearer {owner_token}"}
            st_ws, ws_doc = _http_json(
                f"{api_url}/workspaces",
                method="POST",
                headers=owner_hdr,
                body={"slug": "proto-neg-ws", "title": "Proto Neg WS"},
            )
            assert st_ws == 201
            ws_id = WorkspaceId(UUID(ws_doc["workspace_id"]))
            st_pr, pr_doc = _http_json(
                f"{api_url}/projects",
                method="POST",
                headers=owner_hdr,
                body={
                    "workspace_id": str(ws_id),
                    "slug": "proto-neg-proj",
                    "title": "Proto Neg Proj",
                    "description": "Worker protocol version gate check",
                },
            )
            assert st_pr == 201
            proj_id = ProjectId(UUID(pr_doc["project_id"]))
            st_h, h_doc = _http_json(
                f"{api_url}/hosts",
                method="POST",
                headers=owner_hdr,
                body={"name": "proto-neg-host", "platform": {"os": "linux", "arch": "x86_64"}},
            )
            assert st_h == 201
            host_id = str(h_doc["host_id"])
            st_w, w_doc = _http_json(
                f"{api_url}/workers",
                method="POST",
                headers=owner_hdr,
                body={
                    "workspace_id": str(ws_id),
                    "host_id": host_id,
                    "display_name": "proto-neg-worker",
                    "capabilities": {
                        "runtimes": ["fake"],
                        "isolation_profiles": ["worktree"],
                        "max_concurrency": 1,
                        "platform": {"os": "linux", "arch": "x86_64"},
                        "planner_version": "0.1.0",
                        "labels": [],
                    },
                },
            )
            assert st_w == 201
            worker_id = str(w_doc["worker_id"])
            worker_token = str(w_doc["token_secret"])

            with app.uow_factory(
                RequestMeta("seed-proto-task", Surface.TEST, None, clock.now()), readonly=False
            ) as uow:
                _run, _bundle, tasks = run_adhoc(
                    uow,
                    workspace_id=ws_id,
                    project_id=proj_id,
                    scope_id=ScopeId(proj_id),
                    created_by=owner_id,
                    request=AdhocRequestInput(
                        request_id="proto-neg-req-1",
                        title="Ready task for worker_version gate",
                        instruction_text="Only compatible worker_version may claim this task",
                        work_kind="research",
                    ),
                    ids=app.ids,
                    now=clock.now(),
                )
                ready_task_id = tasks[0].id
                uow.commit()

            def _claim_body(ver: str) -> dict[str, Any]:
                return {
                    "worker_id": worker_id,
                    "host_id": host_id,
                    "workspace_id": str(ws_id),
                    "lease_ttl_seconds": 60,
                    "offer": {
                        "runtimes": ["fake"],
                        "isolation_profiles": ["worktree"],
                        "max_concurrency": 1,
                        "labels": [],
                    },
                    "worker_version": ver,
                }

            # Canonical Rust ClaimAssignmentRequest WITHOUT Planner-Client-Version header:
            # 0.0.9 (too old) and 0.2.0 (incompatible minor/protocol) MUST be explicitly rejected
            for idx, bad_ver in enumerate(("0.0.9", "0.2.0"), start=1):
                st_rej, body_rej = _http_json(
                    f"{api_url}/worker/assignments/claim",
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {worker_token}",
                        "Idempotency-Key": f"claim-bad-ver-{idx}",
                    },
                    body=_claim_body(bad_ver),
                )
                assert st_rej in {422, 426}, (
                    f"expected explicit version rejection for worker_version={bad_ver!r}, "
                    f"got HTTP {st_rej}: {body_rej}"
                )
                assert "assignment_id" not in body_rej
                with app.uow_factory(
                    RequestMeta(f"chk-queued-{idx}", Surface.TEST, None, clock.now()), readonly=True
                ) as uow:
                    assert uow.repo(RunTaskRepository).get(ready_task_id).status is TaskStatus.READY
                    assert uow.repo(AssignmentRepository).active_for_task(ready_task_id) is None

            # Compatible worker_version 0.1.0 claims the still-queued ready task
            st_ok, body_ok = _http_json(
                f"{api_url}/worker/assignments/claim",
                method="POST",
                headers={
                    "Authorization": f"Bearer {worker_token}",
                    "Idempotency-Key": "claim-good-ver-010",
                },
                body=_claim_body("0.1.0"),
            )
            assert st_ok == 200, f"compatible worker_version 0.1.0 claim failed: {st_ok} {body_ok}"
            assert body_ok.get("state") == "active"
            assert body_ok.get("assignment_id")
            assert body_ok.get("task_id") == str(ready_task_id)
    finally:
        app.close()

    # Incompatible orch binary (2.0.0) & contract v2 wheel explicitly rejected by orch_compat separately
    bad_orch_dir = tmp_path / "bad-orch"
    bad_bin = bad_orch_dir / "orch"
    bad_orch_dir.mkdir()
    bad_bin.write_text("#!/bin/sh\necho 'orch 2.0.0'\n", encoding="utf-8")
    bad_bin.chmod(0o755)
    good_orch_dir = tmp_path / "good-orch"
    good_bin = good_orch_dir / "orch"
    good_orch_dir.mkdir()
    good_bin.write_text("#!/bin/sh\necho 'orch 0.1.0'\n", encoding="utf-8")
    good_bin.chmod(0o755)
    bad_whl = tmp_path / "academici_orch-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(bad_whl, "w") as zf:
        zf.writestr(
            "orch_native/__init__.py",
            '__version__ = "0.1.0"\nCONTRACT_VERSION = "v2"\n'
            + "".join(f"def {s}(*a, **k): return None\n" for s in REQUIRED_NATIVE_SYMBOLS),
        )
        zf.writestr(
            "academici_orch-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: academici-orch\nVersion: 0.1.0\n",
        )
        zf.writestr(
            "academici_orch-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    report = detect_orch_compatibility(
        state_dir=tmp_path / "compat-state",
        path_env=str(bad_orch_dir),
        python_path=[],
    )
    assert report.matrix_case == "incompatible"
    assert report.external_cli is not None
    assert report.external_cli.compatible is False
    with pytest.raises(ValidationFailed):
        ensure_orch(
            state_dir=tmp_path / "compat-state-cli",
            path_env="",
            python_path=[],
            bundle=OrchArtifactBundle(version="0.1.0", cli_binary=bad_bin, wheel_source=bad_whl),
        )
    # Compatible 0.1.0 CLI paired with CONTRACT_VERSION="v2" wheel proves wheel contract check itself rejects
    with pytest.raises(ValidationFailed):
        ensure_orch(
            state_dir=tmp_path / "compat-state-whl",
            path_env="",
            python_path=[],
            bundle=OrchArtifactBundle(version="0.1.0", cli_binary=good_bin, wheel_source=bad_whl),
        )


def test_wheel_bytecode_rejection_and_installed_member_integrity(tmp_path: Path) -> None:
    """Reject wheels shipping .pyc/__pycache__ and detect mismatched or missing shipped members."""
    # 1. Wheel shipping a .pyc inside __pycache__ must be rejected cleanly by release verifier & CLI.
    dirty_dir = tmp_path / "dirty-pyc-wheel"
    dirty_whl = _write_synthetic_wheel(
        dirty_dir,
        filename="academici_skills-0.1.0-py3-none-any.whl",
        meta_name="academici-skills",
        license_expr="MIT",
        pkg_name="skills",
    )
    with zipfile.ZipFile(dirty_whl, "a") as zf:
        zf.writestr("skills/__pycache__/__init__.cpython-312.pyc", b"\x00\x00\x00\x00fake-pyc")
    (dirty_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(dirty_dir), encoding="utf-8")

    with pytest.raises(vrb.ArtifactMetadataError, match="bytecode/cache"):
        vrb.verify_release_directory(dirty_dir)
    with pytest.raises(vrb.ArtifactMetadataError, match="bytecode/cache"):
        vrb.verify_offline_wheel_install(
            dirty_dir,
            distributions=("academici-skills==0.1.0",),
            target_venv=tmp_path / "venv-dirty-pyc",
            no_deps=True,
        )
    cli_dirty = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "verify_release_bundle.py"),
            "--release-dir",
            str(dirty_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_dirty.returncode == 1
    assert json.loads(cli_dirty.stdout)["code"] == "ARTIFACT_METADATA_INVALID"

    # 2. Wheel shipping a top-level .pyc outside __pycache__ is also rejected cleanly.
    loose_pyc_dir = tmp_path / "loose-pyc-wheel"
    loose_whl = _write_synthetic_wheel(
        loose_pyc_dir,
        filename="academici_skills-0.1.0-py3-none-any.whl",
        meta_name="academici-skills",
        license_expr="MIT",
        pkg_name="skills",
    )
    with zipfile.ZipFile(loose_whl, "a") as zf:
        zf.writestr("skills/stale.pyc", b"stale-bytecode")
    (loose_pyc_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(loose_pyc_dir), encoding="utf-8")
    with pytest.raises(vrb.ArtifactMetadataError, match="bytecode/cache"):
        vrb.verify_release_directory(loose_pyc_dir)

    # 3. Clean wheel passes even when installer/runtime generates __pycache__/*.pyc on disk (not in RECORD),
    #    while mismatched or missing shipped members in the installed venv fail cleanly.
    clean_dir = tmp_path / "clean-wheel-release"
    clean_whl = _write_synthetic_wheel(
        clean_dir,
        filename="academici_skills-0.1.0-py3-none-any.whl",
        meta_name="academici-skills",
        license_expr="MIT",
        pkg_name="skills",
    )
    (clean_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(clean_dir), encoding="utf-8")
    venv_dir = tmp_path / "venv-clean-integrity"
    ok_report = vrb.verify_offline_wheel_install(
        clean_dir,
        distributions=("academici-skills==0.1.0",),
        target_venv=venv_dir,
        expected_imports=("skills",),
        no_deps=True,
    )
    assert ok_report.verified_imports == ("skills",)

    venv_py = venv_dir / "bin" / "python"
    wheel_info = vrb.inspect_wheel_metadata(clean_whl)
    staged = {(wheel_info.distribution, wheel_info.version): (wheel_info, clean_whl)}
    probe_env = {"HOME": str(tmp_path), "PATH": vrb.build_rustless_path()}

    # Locate installed skills/__init__.py inside the venv and ensure installer/import bytecode exists on disk.
    installed_init = next(venv_dir.glob("lib/python*/site-packages/skills/__init__.py"))
    generated_pyc_dir = installed_init.parent / "__pycache__"
    generated_pyc_dir.mkdir(exist_ok=True)
    generated_pyc = generated_pyc_dir / "__init__.cpython-312.pyc"
    generated_pyc.write_bytes(b"installer-generated-pyc")
    record_file = next(venv_dir.glob("lib/python*/site-packages/academici_skills-0.1.0.dist-info/RECORD"))
    record_file.write_text(
        record_file.read_text(encoding="utf-8").rstrip("\n")
        + "\nskills/__pycache__/__init__.cpython-312.pyc,,\n",
        encoding="utf-8",
    )
    # Installer-generated .pyc not present in the wheel's RECORD is excluded -> verification still passes.
    vrb._verify_installed_internal_distributions(
        venv_py,
        staged_wheels=staged,
        cwd=str(tmp_path),
        env=probe_env,
    )

    # Mismatched shipped member -> fails cleanly with Sha256VerificationError.
    original_init_bytes = installed_init.read_bytes()
    installed_init.write_text('__version__ = "tampered"\n', encoding="utf-8")
    with pytest.raises(vrb.Sha256VerificationError, match=r"skills/__init__\.py"):
        vrb._verify_installed_internal_distributions(
            venv_py,
            staged_wheels=staged,
            cwd=str(tmp_path),
            env=probe_env,
        )

    # Missing shipped member -> fails cleanly with Sha256VerificationError.
    installed_init.unlink()
    with pytest.raises(vrb.Sha256VerificationError, match=r"skills/__init__\.py"):
        vrb._verify_installed_internal_distributions(
            venv_py,
            staged_wheels=staged,
            cwd=str(tmp_path),
            env=probe_env,
        )

    # Restore original file, then pass a wheel with .pyc directly to _verify_installed_internal_distributions
    # to prove defense-in-depth rejects wheel-supplied .pyc even without inspect_wheel_metadata.
    installed_init.write_bytes(original_init_bytes)
    dirty_staged = {(wheel_info.distribution, wheel_info.version): (wheel_info, dirty_whl)}
    with pytest.raises(vrb.ArtifactMetadataError, match="bytecode/cache"):
        vrb._verify_installed_internal_distributions(
            venv_py,
            staged_wheels=dirty_staged,
            cwd=str(tmp_path),
            env=probe_env,
        )


def test_wheel_payload_file_named_record_integrity(tmp_path: Path) -> None:
    """M3: Exempt only ``<dist_info_dir>/RECORD``; verify package payload files named ``RECORD``."""
    release_dir = tmp_path / "payload-record-release"
    whl_path = _write_synthetic_wheel(
        release_dir,
        filename="academici_skills-0.1.0-py3-none-any.whl",
        meta_name="academici-skills",
        license_expr="MIT",
        pkg_name="skills",
    )
    with zipfile.ZipFile(whl_path, "a") as zf:
        zf.writestr("skills/RECORD", "canonical-payload-record-v1\n")
    (release_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(release_dir), encoding="utf-8")

    venv_dir = tmp_path / "venv-payload-record"
    report = vrb.verify_offline_wheel_install(
        release_dir,
        distributions=("academici-skills==0.1.0",),
        target_venv=venv_dir,
        expected_imports=("skills",),
        no_deps=True,
    )
    assert report.verified_imports == ("skills",)

    installed_payload_record = next(venv_dir.glob("lib/python*/site-packages/skills/RECORD"))
    assert installed_payload_record.read_text(encoding="utf-8") == "canonical-payload-record-v1\n"

    venv_py = venv_dir / "bin" / "python"
    wheel_info = vrb.inspect_wheel_metadata(whl_path)
    staged = {(wheel_info.distribution, wheel_info.version): (wheel_info, whl_path)}
    probe_env = {"HOME": str(tmp_path), "PATH": vrb.build_rustless_path()}

    # Altered package payload file named 'RECORD' must fail with Sha256VerificationError.
    installed_payload_record.write_text("tampered-payload-record\n", encoding="utf-8")
    with pytest.raises(vrb.Sha256VerificationError, match=r"skills/RECORD"):
        vrb._verify_installed_internal_distributions(
            venv_py,
            staged_wheels=staged,
            cwd=str(tmp_path),
            env=probe_env,
        )

    # Missing package payload file named 'RECORD' must also fail with Sha256VerificationError.
    installed_payload_record.unlink()
    with pytest.raises(vrb.Sha256VerificationError, match=r"skills/RECORD"):
        vrb._verify_installed_internal_distributions(
            venv_py,
            staged_wheels=staged,
            cwd=str(tmp_path),
            env=probe_env,
        )


# ---------------------------------------------------------------------------
# 3. Standalone skills installs planner-skills-bundle + orch-skills-bundle without owner code
# ---------------------------------------------------------------------------


def test_skills_installs_planner_and_orch_bundles_without_owner_packages(tmp_path: Path) -> None:
    """Install planner-skills-bundle and orch-skills-bundle in clean skills venv without planner/orch."""
    skills_repo = _discover_sibling_repo("skills", "PLANNER_SKILLS_REPO")
    orch_repo = _discover_sibling_repo("orch", "PLANNER_ORCH_REPO")

    bundles_dir = tmp_path / "bundles"
    planner_bundle = build_planner_skills_bundle(bundles_dir, bundle_version="0.1.0")
    assert planner_bundle.archive_path is not None
    assert planner_bundle.manifest_path is not None
    orch_archive, orch_manifest = _export_real_orch_skills_bundle(orch_repo, bundles_dir, version="0.1.0")
    assert orch_archive.stat().st_size == 12288
    orch_manifest_doc = json.loads(orch_manifest.read_text(encoding="utf-8"))
    assert (
        orch_manifest_doc["archive_digest"]
        == "sha256:" + hashlib.sha256(orch_archive.read_bytes()).hexdigest()
    )

    # Verify both data bundles via standalone verifier
    p_rep = vrb.verify_skill_bundle_files(
        planner_bundle.archive_path,
        planner_bundle.manifest_path,
        expected_bundle_id="planner-skills-bundle",
        expected_publisher="academici/planner",
    )
    assert p_rep.skill_keys == _PLANNER_SKILLS
    o_rep = vrb.verify_skill_bundle_files(
        orch_archive,
        orch_manifest,
        expected_bundle_id="orch-skills-bundle",
        expected_publisher="academici/orch",
    )
    assert o_rep.skill_keys == _ORCH_SKILLS

    # Build & install ONLY academici-skills into an isolated clean venv via --no-index --find-links
    wheel_dir = tmp_path / "skills-release"
    wheel_dir.mkdir()
    _uv_build_wheel_offline(skills_repo, wheel_dir)
    (wheel_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(wheel_dir), encoding="utf-8")

    skills_venv = tmp_path / "skills-only-venv"
    install_rep = vrb.verify_offline_wheel_install(
        wheel_dir,
        distributions=("academici-skills==0.1.0",),
        target_venv=skills_venv,
        uv_cache_dir=_uv_cache_dir(),
        expected_imports=("skills",),
    )
    assert install_rep.rustc_on_path is False

    # Inside that clean venv (outside all checkouts, zero planner/orch/skm/psycopg), project both bundles
    checkout = tmp_path / "clean-user-project"
    checkout.mkdir()
    state_dir = tmp_path / "skills-state"
    tampered_archive = tmp_path / "tampered-orch-bundle.tar"
    tampered_bytes = bytearray(orch_archive.read_bytes())
    tampered_bytes[-1] ^= 0x55
    tampered_archive.write_bytes(bytes(tampered_bytes))

    probe_code = """
import importlib, json, sys
from pathlib import Path

for forbidden in ("planner", "orch_native", "skm", "psycopg"):
    try:
        importlib.import_module(forbidden)
    except ModuleNotFoundError:
        pass
    else:
        raise SystemExit(f"FORBIDDEN_IMPORT_PRESENT:{forbidden}")

from skills.api import apply_target_projection
from skills.domain.manifest import SkillError

checkout = Path(sys.argv[1])
state_dir = Path(sys.argv[2])
bundles = [
    (Path(sys.argv[3]), Path(sys.argv[4])),
    (Path(sys.argv[5]), Path(sys.argv[6])),
]
plan, outcome = apply_target_projection(
    checkout,
    "claude_code",
    bundles=bundles,
    state_dir=state_dir,
)
tamper_rejected = False
try:
    apply_target_projection(
        checkout,
        "claude_code",
        bundles=[(Path(sys.argv[7]), Path(sys.argv[6]))],
        state_dir=state_dir,
    )
except SkillError:
    tamper_rejected = True

installed = sorted(p.parent.name for p in (checkout / ".claude" / "skills").glob("*/SKILL.md"))
print(json.dumps({
    "state": outcome.state.value,
    "written_count": len(outcome.written),
    "installed": installed,
    "tamper_rejected": tamper_rejected,
}))
"""
    proc = subprocess.run(
        [
            str(skills_venv / "bin" / "python"),
            "-I",
            "-c",
            probe_code,
            str(checkout),
            str(state_dir),
            str(planner_bundle.archive_path),
            str(planner_bundle.manifest_path),
            str(orch_archive),
            str(orch_manifest),
            str(tampered_archive),
        ],
        cwd=checkout,
        env={"HOME": str(tmp_path), "PATH": vrb.build_rustless_path()},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["state"] == "in_sync"
    assert result["written_count"] >= 7
    assert result["tamper_rejected"] is True
    assert result["installed"] == sorted((*_PLANNER_SKILLS, *_ORCH_SKILLS))


# ---------------------------------------------------------------------------
# 4. Fast A (planner HTTP) + B (planner CLI) + C (real orch worker binary) memory smoke
# ---------------------------------------------------------------------------


def test_abc_memory_smoke_with_real_orch_worker_binary(tmp_path: Path) -> None:  # noqa: PLR0915
    """Run real A (planner HTTP) + B (planner CLI) + C (orch worker binary) smoke on memory backend."""
    _ensure_real_orch_native()
    orch_bin = _discover_orch_binary()

    clock = _MutableClock(datetime(2026, 12, 16, 2, 0, 0, tzinfo=UTC))
    app = build_memory_app(clock=clock, entropy=_StaticEntropy(707), pepper=_PEPPER)
    owner_id, owner_token = _seed_owner(app)
    try:
        with _live_planner_server(app) as (base_url, api_url):
            # Node B: configure planner CLI HTTP profile pointing to Node A
            client_home = tmp_path / "node-b-home"
            client_home.mkdir()
            token_file = client_home / "owner.token"
            token_file.write_text(owner_token, encoding="utf-8")
            token_file.chmod(0o600)
            cli_env = {
                "HOME": str(client_home),
                "XDG_CONFIG_HOME": str(client_home / ".config"),
                "XDG_STATE_HOME": str(client_home / ".local" / "state"),
                "PATH": os.environ.get("PATH", ""),
            }

            # Register HTTP profile via planner CLI (`instance add` + `whoami`)
            out_buf, err_buf = io.StringIO(), io.StringIO()
            add_rc = cli_main(
                [
                    "instance",
                    "add",
                    "server-a",
                    "--mode",
                    "http",
                    "--api-endpoint",
                    api_url,
                    "--instance-id",
                    str(app.instance_id),
                    "--credential",
                    f"secret://file/{token_file}",
                    "--allow-loopback-http",
                ],
                environ=cli_env,
                home=client_home,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert add_rc == 0, err_buf.getvalue()

            out_buf, err_buf = io.StringIO(), io.StringIO()
            whoami_rc = cli_main(
                ["--json", "--instance", "server-a", "whoami"],
                environ=cli_env,
                home=client_home,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert whoami_rc == 0, err_buf.getvalue()
            whoami_doc = json.loads(out_buf.getvalue())
            assert whoami_doc["ok"] is True
            assert whoami_doc["data"]["principal"]["principal_id"] == str(owner_id)

            # Node B creates workspace, project, host, and worker on Node A via HTTP SDK
            with sdk_connect(profile="server-a", environ=cli_env, home=client_home) as client_b:
                assert cast(Any, client_b.ask(WhoAmI())).principal.principal_id == owner_id
                ws_res = cast(
                    Any,
                    client_b.dispatch(
                        CreateWorkspace(slug="abc-smoke", title="ABC Smoke Workspace"),
                        idempotency_key=client_b.new_idempotency_key(),
                    ),
                )
                workspace_id = WorkspaceId(ws_res.workspace_id)
                proj_res = cast(
                    Any,
                    client_b.dispatch(
                        CreateProject(
                            workspace_id=workspace_id,
                            slug="abc-proj",
                            title="ABC Smoke Project",
                            description="3-node memory smoke",
                        ),
                        idempotency_key=client_b.new_idempotency_key(),
                    ),
                )
                project_id = ProjectId(proj_res.project_id)
                host_res = cast(
                    Any,
                    client_b.dispatch(
                        RegisterHost.from_json(
                            {"name": "worker-c-host", "platform": {"os": "linux", "arch": "x86_64"}}
                        ),
                        idempotency_key=client_b.new_idempotency_key(),
                    ),
                )
                host_id = host_res.host_id
                worker_res = cast(
                    Any,
                    client_b.dispatch(
                        RegisterWorker.from_json(
                            {
                                "workspace_id": str(workspace_id),
                                "host_id": str(host_id),
                                "display_name": "worker-c",
                                "capabilities": {
                                    "runtimes": ["fake"],
                                    "isolation_profiles": ["worktree"],
                                    "max_concurrency": 1,
                                    "platform": {"os": "linux", "arch": "x86_64"},
                                    "planner_version": "0.1.0",
                                    "labels": ["smoke"],
                                },
                            }
                        ),
                    ),
                )
                worker_id = worker_res.worker_id
                worker_token = str(worker_res.token_secret)

            # Schedule a clean ad-hoc ExecutionSpec run on Server A (zero quick-fix)
            meta = RequestMeta("abc-smoke-start", Surface.API, None, clock.now())
            with app.uow_factory(meta, readonly=False) as uow:
                run_scope_id = ScopeId(app.ids.new_id())
                uow.repo(ScopeRegistry).create(
                    run_scope_id,
                    ScopeKind.RUN,
                    parent=ScopeId(project_id),
                    workspace_id=workspace_id,
                )
                run, _bundle, tasks = run_adhoc(
                    uow,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    scope_id=run_scope_id,
                    created_by=owner_id,
                    request=AdhocRequestInput(
                        request_id="abc-smoke-req-1",
                        title="ABC Smoke Adhoc Task",
                        instruction_text="Execute stage on standalone Rust orch worker binary",
                        work_kind="docs",
                        write_scope=("README.md",),
                    ),
                    ids=app.ids,
                    now=clock.now(),
                )
                task = tasks[0]
                uow.commit()

            # Build a canonical skm-output-v2 manifest so orch worker seals it via POST /outputs
            repo_id = str(app.ids.new_id())
            base_sha, head_sha, tree_sha, blob_sha = "1" * 40, "2" * 40, "3" * 40, "4" * 40
            path_b64 = base64.urlsafe_b64encode(b"README.md").decode("ascii").rstrip("=")
            canonical_tree = json.dumps(
                [
                    "skm-output-v2",
                    [
                        [
                            "primary",
                            repo_id,
                            "sha1",
                            base_sha,
                            head_sha,
                            tree_sha,
                            [[path_b64, f"100644 {blob_sha}"]],
                        ]
                    ],
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            tree_digest = "sha256:" + hashlib.sha256(canonical_tree).hexdigest()
            output_manifest_json = json.dumps(
                {
                    "algorithm": "skm-output-v2",
                    "mounts": [
                        {
                            "mount": "primary",
                            "repository_id": repo_id,
                            "object_format": "sha1",
                            "base_commit": base_sha,
                            "head_commit": head_sha,
                            "tree_sha": tree_sha,
                        }
                    ],
                    "changed_paths": [
                        {"mount": "primary", "path_bytes": path_b64, "fingerprint": f"100644 {blob_sha}"}
                    ],
                    "tree_digest": tree_digest,
                },
                separators=(",", ":"),
            )

            # Node C: prepare Python-free POSIX stage executor script + isolated worker environment
            worker_home = tmp_path / "node-c-home"
            worker_home.mkdir()
            worker_state = worker_home / ".local" / "state" / "orch"
            trace_file = tmp_path / "worker-c-stage-trace.log"
            prep_json = (
                '{"outcome_kind":"success","outcome":'
                '{"environment_id":"01900000-0000-7000-8000-000000000042","kind":"git_worktree"}}'
            )
            step_json = (
                '{"outcome_kind":"success","outcome":'
                '{"step_id":"%s","role_result":{"summary":"completed on worker C"}},'
                f'"output_manifest":{output_manifest_json}}}'
            )
            trace_line = (
                'printf "%s|%s|%s\\n" "$ORCH_STAGE_ID" "$ORCH_STAGE_TYPE" '
                f'"${{ORCH_STAGE_SOCKET:-}}" >> "{trace_file}"\n'
            )
            stage_script = tmp_path / "stage_exec.sh"
            stage_script.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                # Worker credentials must NEVER leak into stage subprocess env
                'if [ -n "${ORCH_WORKER_TOKEN:-}" ] || [ -n "${SKM_API_TOKEN:-}" ]; then\n'
                '  echo "TOKEN_LEAKED" >&2\n'
                "  exit 99\n"
                "fi\n"
                f"{trace_line}"
                'if [ "$ORCH_STAGE_TYPE" = "prepare_environment" ]; then\n'
                f"  printf '{prep_json}' > \"$ORCH_STAGE_RESULT_PATH\"\n"
                "  exit 0\n"
                "fi\n"
                'if [ "$ORCH_STAGE_TYPE" = "agent_step" ]; then\n'
                '  test -s "$ORCH_PROMPT_PATH"\n'
                '  test -S "$ORCH_STAGE_SOCKET"\n'
                f'  printf \'{step_json}\' "$ORCH_STEP_ID" > "$ORCH_STAGE_RESULT_PATH"\n'
                "  exit 0\n"
                "fi\n"
                'echo "UNEXPECTED_STAGE:$ORCH_STAGE_TYPE" >&2\n'
                "exit 2\n",
                encoding="utf-8",
            )
            stage_script.chmod(0o755)

            worker_bin_dir = _build_pythonless_bin_dir(tmp_path / "node-c-bin")
            worker_env = {
                "HOME": str(worker_home),
                "XDG_STATE_HOME": str(worker_home / ".local" / "state"),
                "XDG_CONFIG_HOME": str(worker_home / ".config"),
                "TMPDIR": str(tmp_path),
                "PATH": str(worker_bin_dir),
            }
            assert shutil.which("python3", path=worker_env["PATH"]) is None
            assert shutil.which("planner", path=worker_env["PATH"]) is None
            assert shutil.which("skills", path=worker_env["PATH"]) is None
            assert shutil.which("skm", path=worker_env["PATH"]) is None

            worker_proc = subprocess.run(
                [
                    str(orch_bin),
                    "--json",
                    "worker",
                    "run",
                    "--once",
                    "--server",
                    base_url,
                    "--token",
                    worker_token,
                    "--workspace-id",
                    str(workspace_id),
                    "--worker-id",
                    str(worker_id),
                    "--host-id",
                    str(host_id),
                    "--runtime",
                    "fake",
                    "--isolation-profile",
                    "worktree",
                    "--stage-command",
                    str(stage_script),
                ],
                cwd=worker_home,
                env=worker_env,
                capture_output=True,
                text=True,
                timeout=20.0,
                check=False,
            )
            assert worker_proc.returncode == 0, worker_proc.stdout + worker_proc.stderr
            worker_out = json.loads(worker_proc.stdout)
            assert worker_out["ok"] is True
            assert worker_out["result"]["summary"]["assignments_completed"] == 1
            assert worker_out["result"]["local_sqlite_journal"] is False

            # Verify worker C created ZERO local SQLite journal files
            sqlite_files = list(worker_home.rglob("*.sqlite*")) + list(worker_home.rglob("*.db"))
            assert sqlite_files == [], f"worker mode must not create local SQLite journal: {sqlite_files}"
            assert not (worker_state / "runs.db").exists()

            # Verify both prepare + execute stages ran on worker C, with Phase-B + Stage MCP socket
            trace_lines = [line for line in trace_file.read_text(encoding="utf-8").splitlines() if line]
            assert len(trace_lines) == 2
            assert trace_lines[0].startswith("prepare|prepare_environment|")
            assert trace_lines[1].startswith("execute|agent_step|")
            assert trace_lines[1].split("|")[2] != ""

            # Verify authoritative Server A state: task accepted with sealed output, Phase-B finalized
            with app.uow_factory(
                RequestMeta("verify-abc", Surface.TEST, None, clock.now()), readonly=True
            ) as uow:
                final_task = uow.repo(RunTaskRepository).get(task.id)
                final_run = uow.repo(RunRepository).get(run.id)
                manifests = uow.repo(ContextManifestRepository).list_for_run(run.id)
                assert final_task.status is TaskStatus.ACCEPTED
                assert final_task.output_digest is not None
                assert final_task.output_digest.startswith("sha256:")
                assert final_task.current_attempt_id is not None
                final_attempt = uow.repo(AttemptRepository).get(final_task.current_attempt_id)
                assert final_attempt.state is AttemptState.SUCCEEDED
                assert final_attempt.output_digest == final_task.output_digest
                assert final_attempt.output_payload is not None
                sealed_outputs = cast("list[dict[str, Any]]", final_attempt.output_payload["sealed_outputs"])
                assert len(sealed_outputs) == 1
                assert sealed_outputs[0]["tree_digest"] == tree_digest
                assert uow.repo(AssignmentRepository).active_for_task(task.id) is None
                assert final_run.status is RunStatus.RUNNING
                assert schedule_ready_tasks(uow, run_id=run.id, now=clock.now()) == ()
                assert len(manifests) == 1
                assert manifests[0].state is ManifestState.FINAL

            # Verify Node B still queries Node A cleanly after worker C completed
            with sdk_connect(profile="server-a", environ=cli_env, home=client_home) as client_b:
                projects_view = cast(Any, client_b.ask(ListProjects(workspace_id=workspace_id)))
                assert len(projects_view.items) == 1
                assert projects_view.items[0].project_id == project_id
    finally:
        app.close()
