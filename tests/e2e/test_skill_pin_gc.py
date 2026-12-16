"""End-to-end skill pinning, mid-run catalog update, GC preservation, and worker recovery (FC-08)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override
from uuid import UUID

import pytest

from planner.bootstrap import App, StaticTokenPepper, build_app, build_memory_app, token_authenticator
from planner.entrypoints.api import create_app
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, NotFound
from planner.kernel.gateways import GatewayTable
from planner.kernel.ids import (
    FileVersionId,
    PrincipalId,
    ProjectId,
    ResourceVersionId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import Role
from planner.modules.access.domain.token import ApiToken, TokenId, TokenKind, generate_secret, hash_secret
from planner.modules.access.ports import (
    MembershipRepository,
    PrincipalRepository,
    TokenPepperSource,
    TokenRepository,
)
from planner.modules.artifacts.domain.access_grant import AccessGrant, AccessGrantId, GrantReason
from planner.modules.artifacts.domain.blob import ContentDigest
from planner.modules.artifacts.domain.staged_blob import StagedBlob, StagedBlobId
from planner.modules.artifacts.generated.commands import (
    AddFile,
    AddFileDefsStagedBlobRef,
    AddFileDefsVersionSource,
    AddFileVersion,
    AddFileVersionDefsStagedBlobRef,
    AddFileVersionDefsVersionSource,
    ExpireStagedBlobs,
    FileOrigin,
)
from planner.modules.artifacts.ports import (
    AccessGrantRepository,
    BlobLocationRef,
    BlobRepository,
    BlobStore,
    FileRepository,
    FileVersionRepository,
    StagedBlobRepository,
)
from planner.modules.context.public import (
    BlockType,
    BudgetClass,
    ContextManifestRepository,
    DraftBlockInput,
    assemble_context_draft,
    get_context_manifest,
    sha256_text,
)
from planner.modules.execution.public import (
    AdhocRequestInput,
    ExecutionBundleRepository,
    ResourcePin,
    RunRepository,
    RunTaskRepository,
    TaskStatus,
    run_adhoc,
)
from planner.modules.extensions.public import (
    PinnedResource,
    PinnedResourceRegistry,
    ResourceKind,
    SemVer,
    build_planner_skills_bundle,
    list_pinned_resources,
    pin_resource,
    resolve_pinned_resource,
)
from planner.modules.workspace.public import CreateProject, CreateWorkspace, RegisterHost, RegisterWorker
from planner.platform.config.bootstrap import WebAuthConfig

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import verify_release_bundle as vrb  # noqa: E402

pytestmark = [pytest.mark.e2e]

_PEPPER = b"test-e2e-skill-pin-gc-pepper32b!"


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 811) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


def _discover_sibling_repo(repo_name: str, env_var: str) -> Path:
    if explicit := os.environ.get(env_var):
        cand = Path(explicit).expanduser().resolve()
        if cand.is_dir():
            return cand
    roots = [_REPO_ROOT.parent, Path.home() / "projects" / "packages"]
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
            roots.insert(0, common.resolve().parent.parent)
    for root in roots:
        cand = root / repo_name
        if cand.is_dir():
            return cand
    raise AssertionError(f"sibling repo {repo_name!r} not found")


def _discover_orch_native_site() -> Path:
    if explicit := os.environ.get("ORCH_NATIVE_SITE"):
        cand = Path(explicit).expanduser().resolve()
        if (cand / "orch_native" / "__init__.py").is_file():
            return cand
    uv_bin = shutil.which("uv")
    if uv_bin is not None:
        proc = subprocess.run(
            [uv_bin, "--color", "never", "cache", "dir"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            archive_root = Path(proc.stdout.strip()) / "archive-v0"
            if archive_root.is_dir():
                for dist_info in sorted(archive_root.glob("*/academici_orch-*.dist-info"), reverse=True):
                    pkg_dir = dist_info.parent / "orch_native"
                    if (pkg_dir / "__init__.py").is_file() and list(pkg_dir.glob("_orch*.so")):
                        return dist_info.parent
    raise AssertionError("compiled orch_native not found")


def _ensure_orch_native() -> None:
    try:
        __import__("orch_native")
    except ModuleNotFoundError:
        site = _discover_orch_native_site()
        if str(site) not in sys.path:
            sys.path.insert(0, str(site))
        __import__("orch_native")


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
    candidates.extend(
        [
            _REPO_ROOT.parent / "orch" / "target" / "release" / "orch",
            _REPO_ROOT.parent / "orch" / "target" / "debug" / "orch",
            Path.home() / "projects" / "packages" / "orch" / "target" / "release" / "orch",
            Path.home() / "projects" / "packages" / "orch" / "target" / "debug" / "orch",
        ]
    )
    if on_path := shutil.which("orch"):
        candidates.append(Path(on_path))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise AssertionError("compiled orch binary not found (set ORCH_BIN)")


def _active_pepper(app: App) -> bytes:
    """Return the active pepper from ``app``'s ``TokenPepperSource``, falling back to ``_PEPPER``."""
    if app.gateways.has(TokenPepperSource):
        return app.gateways.get(TokenPepperSource).pepper()
    return _PEPPER


def _with_preserved_pepper(app: App, pepper: bytes | None) -> App:
    """Ensure restarted PG apps preserve the initial instance's ``TokenPepperSource``."""
    if pepper is None or _active_pepper(app) == pepper:
        return app
    pepper_gateway = StaticTokenPepper(pepper)
    entries = dict(app.gateways.entries)
    entries[TokenPepperSource] = pepper_gateway
    gateways = GatewayTable(entries, app.gateways.kind)
    if hasattr(app.bus, "_gateways"):
        app.bus._gateways = gateways
    return replace(
        app,
        gateways=gateways,
        authenticator=token_authenticator(app.uow_factory, pepper_gateway, app.clock),
    )


def _open_e2e_app(
    *,
    clock: _MutableClock,
    entropy: _StaticEntropy,
    instance_id: UUID | None = None,
    memory_state: Any | None = None,
    pepper: bytes | None = None,
    web_auth: WebAuthConfig | None = None,
) -> tuple[App, bool]:
    """Open PostgreSQL-backed ``App`` when ``PLANNER_REQUIRE_PG=1`` (FC-08), else fast memory ``App``."""
    if os.environ.get("PLANNER_REQUIRE_PG") == "1":
        dsn = os.environ.get("PLANNER_TEST_DATABASE_URL") or os.environ.get("PLANNER_DATABASE_URL")
        assert dsn, "PLANNER_REQUIRE_PG=1 requires PLANNER_TEST_DATABASE_URL or PLANNER_DATABASE_URL"
        import psycopg  # type: ignore[import-not-found]

        with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
            cur.execute("SHOW server_version_num")
            row = cur.fetchone()
            assert row is not None, "PostgreSQL server_version_num returned no row"
            assert int(row[0]) >= 160000, f"PostgreSQL 16+ required, got {row}"
        overrides: dict[str, Any] = {"storage.backend": "postgres", "storage.postgres.dsn": dsn}
        if instance_id is not None:
            overrides["instance_id"] = str(instance_id)
        pg_app = build_app(backend="postgres", web_auth=web_auth, settings_overrides=overrides)
        return _with_preserved_pepper(pg_app, pepper), True
    kwargs: dict[str, Any] = {
        "clock": clock,
        "entropy": entropy,
        "pepper": pepper if pepper is not None else _PEPPER,
    }
    if web_auth is not None:
        kwargs["web_auth"] = web_auth
    if instance_id is not None:
        kwargs["instance_id"] = instance_id
    if memory_state is not None:
        kwargs["state"] = memory_state
    return build_memory_app(**kwargs), False


def _prepare_expired_control_staged_blob(
    app: App,
    *,
    workspace_id: WorkspaceId,
    created_by: PrincipalId,
    content: bytes,
    expected_digest: str,
    media_type: str = "text/markdown",
) -> tuple[StagedBlobId, BlobLocationRef]:
    """Stage, promote, and record an unconsumed control StagedBlob expired relative to ``app.clock.now()``."""
    store = app.gateways.get(BlobStore)
    staged_handle = store.stage(workspace_id, (content,))
    location = store.promote(staged_handle, expected_digest=expected_digest)
    staged_id = StagedBlobId(app.ids.new_id())
    app_now = app.clock.now()
    expires_at = app_now - timedelta(hours=1)
    with app.uow_factory(
        RequestMeta("seed-expired-control", Surface.TEST, None, app_now), readonly=False
    ) as uow:
        uow.repo(StagedBlobRepository).add(
            StagedBlob(
                id=staged_id,
                workspace_id=workspace_id,
                digest=ContentDigest(expected_digest),
                size_bytes=len(content),
                media_type=media_type,
                detected_media_type=media_type,
                backend_id=str(location["backend_id"]),
                storage_key=str(location["storage_key"]),
                created_by=created_by,
                created_at=expires_at - timedelta(hours=24),
                expires_at=expires_at,
                consumed_at=None,
                consumed_request_id=None,
            )
        )
        uow.commit()
    return staged_id, location


@contextmanager
def _live_server(app: App) -> Generator[str]:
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
    port = int(server.server_address[1])
    asgi_holder.append(create_app(app, settings={"api.bind": f"127.0.0.1:{port}"}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_pinned_skill_survives_catalog_update_gc_and_restart_without_skills_pkg(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    """Pin skill v1 blob in active run, publish v2, sweep expired control blob via GC, restart A & worker."""
    _ensure_orch_native()
    orch_bin = _discover_orch_binary()
    assert "skills" not in sys.modules

    clock = _MutableClock(datetime(2026, 12, 16, 4, 0, 0, tzinfo=UTC))
    app1, using_pg = _open_e2e_app(clock=clock, entropy=_StaticEntropy(812))

    owner_id = PrincipalId(app1.ids.new_id())
    gc_service_id = PrincipalId(app1.ids.new_id())
    owner_secret = generate_secret(_StaticEntropy(813).bytes)

    skill_v1_body = "# Methodology v1\nPinned content for active run.\n"
    skill_v1_bytes = skill_v1_body.encode("utf-8")
    skill_v1_digest = sha256_text(skill_v1_body)

    skill_v2_body = "# Methodology v2\nNewer catalog release published mid-run.\n"
    skill_v2_bytes = skill_v2_body.encode("utf-8")
    skill_v2_digest = sha256_text(skill_v2_body)

    unpinned_control_body = "# Unpinned temporary staged upload eligible for GC\n"
    unpinned_control_bytes = unpinned_control_body.encode("utf-8")
    unpinned_control_digest = sha256_text(unpinned_control_body)
    tampered_v1_digest = sha256_text("# Tampered content under v1\n")

    now = app1.clock.now()
    with app1.uow_factory(RequestMeta("seed-principals", Surface.TEST, None, now), readonly=False) as uow:
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="Pin Owner",
                state=PrincipalState.ACTIVE,
                created_at=now,
                created_by=None,
                row_version=1,
            )
        )
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=ScopeId(app1.instance_id),
                principal_id=owner_id,
                role=Role.OWNER,
                granted_at=now,
                granted_by=None,
            )
        )
        uow.repo(TokenRepository).add(
            ApiToken(
                id=TokenId(app1.ids.new_id()),
                principal_id=owner_id,
                name="pin-owner",
                kind=TokenKind.PERSONAL,
                prefix=owner_secret.prefix,
                secret_hash=hash_secret(owner_secret, _active_pepper(app1)),
                scope_id=None,
                permissions=None,
                expires_at=now + timedelta(days=30),
                created_at=now,
                created_by=owner_id,
                last_used_at=None,
                revoked_at=None,
                revoked_by=None,
                assignment_id=None,
                step_id=None,
                superseded_by=None,
            )
        )
        uow.repo(PrincipalRepository).add(
            Principal(
                id=gc_service_id,
                kind=PrincipalKind.SERVICE,
                display_name="staging-gc",
                state=PrincipalState.ACTIVE,
                created_at=now,
                created_by=None,
                row_version=1,
            )
        )
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=ScopeId(app1.instance_id),
                principal_id=gc_service_id,
                role=Role.OWNER,
                granted_at=now,
                granted_by=None,
            )
        )
        uow.commit()

    owner_actor = Actor(owner_id, PrincipalKind.HUMAN, "Pin Owner")
    owner_client = app1.client(actor=owner_actor, surface=Surface.API)
    ws_id = WorkspaceId(
        cast(Any, owner_client.dispatch(CreateWorkspace(slug="pin-ws", title="Pin Workspace"))).workspace_id
    )
    proj_id = ProjectId(
        cast(
            Any,
            owner_client.dispatch(
                CreateProject(
                    workspace_id=ws_id,
                    slug="pin-proj",
                    title="Pin Project",
                    description="Skill pin & GC E2E",
                )
            ),
        ).project_id
    )
    host_id = cast(
        Any,
        owner_client.dispatch(
            RegisterHost.from_json({"name": "pin-host", "platform": {"os": "linux", "arch": "x86_64"}})
        ),
    ).host_id
    worker_res = cast(
        Any,
        owner_client.dispatch(
            RegisterWorker.from_json(
                {
                    "workspace_id": str(ws_id),
                    "host_id": str(host_id),
                    "display_name": "pin-worker",
                    "capabilities": {
                        "runtimes": ["fake"],
                        "isolation_profiles": ["worktree"],
                        "max_concurrency": 1,
                        "platform": {"os": "linux", "arch": "x86_64"},
                        "planner_version": "0.1.0",
                        "labels": [],
                    },
                }
            )
        ),
    )
    worker_id = worker_res.worker_id
    worker_principal_id = PrincipalId(worker_res.principal_id)
    worker_token = str(worker_res.token_secret)

    # 1. Upload & commit skill v1 into BlobStore + FileVersion, and stage an unpinned control blob
    staged_v1 = owner_client.upload_blob(
        ws_id,
        (skill_v1_bytes,),
        size=len(skill_v1_bytes),
        expected_digest=skill_v1_digest,
        media_type="text/markdown",
    )
    file_v1 = cast(
        Any,
        owner_client.dispatch(
            AddFile(
                workspace_id=ws_id,
                project_id=proj_id,
                title="review-methodology",
                origin=FileOrigin.IMPORT,
                blob=AddFileDefsStagedBlobRef(
                    staged_blob_id=staged_v1.staged_blob_id,
                    workspace_id=ws_id,
                    digest=staged_v1.digest,
                    size=staged_v1.size,
                    media_type=staged_v1.media_type,
                ),
                original_filename="SKILL.md",
                declared_media_type="text/markdown",
                source=AddFileDefsVersionSource(kind="import", ref="skill:review-methodology@1.0.0"),
            )
        ),
    )
    v1_file_id = file_v1.file_id
    v1_version_id = FileVersionId(file_v1.file_version_id)

    # Unpinned, unreferenced control blob: stays staged (never committed), eligible for ExpireStagedBlobs GC
    control_staged_id, control_location = _prepare_expired_control_staged_blob(
        app1,
        workspace_id=ws_id,
        created_by=owner_id,
        content=unpinned_control_bytes,
        expected_digest=unpinned_control_digest,
        media_type="text/markdown",
    )

    store1 = app1.gateways.get(BlobStore)
    with app1.uow_factory(RequestMeta("inspect-locations", Surface.TEST, None, now), readonly=True) as uow:
        v1_ver_row = uow.repo(FileVersionRepository).get(v1_version_id)
        v1_blob_locs = uow.repo(BlobRepository).locations(v1_ver_row.blob_id)
        assert v1_blob_locs, "committed v1 skill blob must have a physical BlobLocation"
        v1_location: BlobLocationRef = {
            "backend_id": v1_blob_locs[0].backend_id,
            "storage_key": v1_blob_locs[0].storage_key,
            "storage_version": v1_blob_locs[0].storage_version,
        }
    assert store1.exists(v1_location), "pinned v1 blob must exist in BlobStore before GC"
    assert store1.exists(control_location), "unpinned control blob must exist in BlobStore before GC"

    # Read committed v1 content from BlobStore via open_file_version_content for the run's ContextDraft
    with owner_client.open_file_version_content(v1_version_id) as stream_v1:
        stored_v1_text = stream_v1.read().decode("utf-8")
    assert stored_v1_text == skill_v1_body

    with app1.uow_factory(RequestMeta("seed-pin", Surface.TEST, None, now), readonly=False) as uow:
        pinned_v1 = pin_resource(
            uow,
            scope_id=ScopeId(proj_id),
            kind=ResourceKind.SKILL,
            key="review-methodology",
            version=SemVer.parse("1.0.0"),
            digest=skill_v1_digest,
            manifest={
                "key": "review-methodology",
                "version": "1.0.0",
                "publisher": "academici/skills",
                "file_id": str(v1_file_id),
                "file_version_id": str(v1_version_id),
            },
            pinned_by=owner_id,
            pinned_at=now,
        )
        run_scope = ScopeId(app1.ids.new_id())
        uow.repo(ScopeRegistry).create(run_scope, ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id)
        run, bundle, tasks = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=run_scope,
            created_by=owner_id,
            request=AdhocRequestInput(
                request_id="pin-gc-req-1",
                title="Run with pinned external skill v1",
                instruction_text=f"Fetch pinned skill v1 version_id={v1_version_id} digest={skill_v1_digest}",
                work_kind="research",
            ),
            resource_pins=(
                ResourcePin(
                    kind="skill",
                    key="review-methodology",
                    resource_version_id=ResourceVersionId(pinned_v1.id),
                    digest=skill_v1_digest,
                ),
            ),
            ids=app1.ids,
            now=now,
        )
        uow.repo(ScopeRegistry).create(
            ScopeId(run.id), ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id
        )
        manifest = assemble_context_draft(
            uow,
            manifest_id=cast("Any", app1.ids.new_id()),
            workspace_id=ws_id,
            project_id=proj_id,
            blocks=(
                DraftBlockInput(
                    block_type=BlockType.SKILLS,
                    budget_class=BudgetClass.SUPPORTING,
                    mandatory=True,
                    source_kind="pinned_skill",
                    source_ref=f"skill:review-methodology@1.0.0#{v1_version_id}",
                    source_version=skill_v1_digest,
                    trust="verified_bundle",
                    text=stored_v1_text,
                    reason="pinned_by_run",
                ),
            ),
            host_inputs=(),
            total_limit=50_000,
            run_id=run.id,
            task_id=tasks[0].id,
            created_at=now,
        )
        uow.repo(AccessGrantRepository).add_many(
            (
                AccessGrant(
                    id=AccessGrantId(app1.ids.new_id()),
                    workspace_id=ws_id,
                    principal_id=worker_principal_id,
                    file_version_id=v1_version_id,
                    reason=GrantReason.ASSIGNMENT,
                    ref=f"run:{run.id}",
                    expires_at=now + timedelta(days=7),
                    created_at=now,
                    revoked_at=None,
                ),
            )
        )
        uow.commit()

    # 2. Mid-run catalog update: upload & publish v2.0.0 AND verify digest-conflict immutability on v1.0.0
    clock.advance(timedelta(minutes=5))
    staged_v2 = owner_client.upload_blob(
        ws_id,
        (skill_v2_bytes,),
        size=len(skill_v2_bytes),
        expected_digest=skill_v2_digest,
        media_type="text/markdown",
    )
    with app1.uow_factory(
        RequestMeta("file-row-ver", Surface.TEST, None, app1.clock.now()), readonly=True
    ) as uow:
        file_row_ver = uow.repo(FileRepository).get(v1_file_id).row_version
    file_v2 = cast(
        Any,
        owner_client.dispatch(
            AddFileVersion(
                file_id=v1_file_id,
                expected_row_version=file_row_ver,
                blob=AddFileVersionDefsStagedBlobRef(
                    staged_blob_id=staged_v2.staged_blob_id,
                    workspace_id=ws_id,
                    digest=staged_v2.digest,
                    size=staged_v2.size,
                    media_type=staged_v2.media_type,
                ),
                original_filename="SKILL.md",
                declared_media_type="text/markdown",
                source=AddFileVersionDefsVersionSource(kind="import", ref="skill:review-methodology@2.0.0"),
            )
        ),
    )
    v2_version_id = FileVersionId(file_v2.file_version_id)
    with app1.uow_factory(
        RequestMeta("update-cat", Surface.TEST, None, app1.clock.now()), readonly=False
    ) as uow:
        pin_resource(
            uow,
            scope_id=ScopeId(proj_id),
            kind=ResourceKind.SKILL,
            key="review-methodology",
            version=SemVer.parse("2.0.0"),
            digest=skill_v2_digest,
            manifest={"key": "review-methodology", "version": "2.0.0", "publisher": "academici/skills"},
            pinned_by=owner_id,
            pinned_at=app1.clock.now(),
        )
        registry = PinnedResourceRegistry(
            list_pinned_resources(uow, scope_id=ScopeId(proj_id), kind=ResourceKind.SKILL)
        )
        with pytest.raises(Conflict) as conflict_exc:
            registry.register(
                PinnedResource(
                    id=pinned_v1.id,
                    scope_id=ScopeId(proj_id),
                    kind=ResourceKind.SKILL,
                    key="review-methodology",
                    version=SemVer.parse("1.0.0"),
                    digest=tampered_v1_digest,
                    manifest={"key": "review-methodology", "version": "1.0.0"},
                    pinned_by=owner_id,
                    pinned_at=app1.clock.now(),
                )
            )
        assert conflict_exc.value.code is ErrorCode.EXTENSION_DIGEST_CONFLICT
        with pytest.raises(NotFound):
            resolve_pinned_resource(
                uow,
                scope_id=ScopeId(proj_id),
                kind=ResourceKind.SKILL,
                key="review-methodology",
                version="1.0.0",
                digest=tampered_v1_digest,
            )
        uow.commit()

    # 3. Advance local clock past 24h staging TTL (memory mode) and verify the control staged blob
    #    is expired relative to app1.clock.now() before running real ExpireStagedBlobs GC:
    #    - unpinned control staged blob MUST be expired and physically deleted
    #    - pinned v1 blob MUST survive GC intact
    clock.advance(timedelta(hours=26))
    with app1.uow_factory(
        RequestMeta("verify-control-expired", Surface.TEST, None, app1.clock.now()), readonly=True
    ) as uow:
        control_before_gc = uow.repo(StagedBlobRepository).get_for_update(control_staged_id)
        assert control_before_gc.expires_at <= app1.clock.now(), (
            f"control staged blob must have expires_at <= app1.clock.now(): "
            f"{control_before_gc.expires_at!r} > {app1.clock.now()!r}"
        )
    gc_actor = Actor(gc_service_id, PrincipalKind.SERVICE, "staging-gc")
    gc_result = cast(
        Any,
        app1.bus.dispatch(
            ExpireStagedBlobs(limit=100),
            actor=gc_actor,
            meta=RequestMeta("gc-tick", Surface.BACKGROUND, None, app1.clock.now()),
        ),
    )
    assert gc_result.expired >= 1, f"GC must expire the unpinned control staged blob, got {gc_result}"
    assert gc_result.objects_deleted >= 1, (
        f"GC must physically delete the unpinned control object, got {gc_result}"
    )
    assert not store1.exists(control_location), "unpinned control object must be removed by GC"
    assert store1.exists(v1_location), "pinned v1 skill blob must survive GC"

    # 4. Restart Server A (PG16 reads from DB + LocalBlobStore; memory mode mounts surviving objects)
    shared_state = None if using_pg else (app1.backend.committed if app1.backend is not None else None)
    surviving_objects: list[bytes] = []
    if not using_pg:
        for loc in store1.iter_objects(ws_id):
            with store1.open(loc) as blob_handle:
                surviving_objects.append(blob_handle.read())
    instance_id = app1.instance_id
    active_pepper = _active_pepper(app1)
    web_auth = app1.web_auth
    app1.close()
    app2, _ = _open_e2e_app(
        clock=clock,
        entropy=_StaticEntropy(899),
        instance_id=instance_id,
        memory_state=shared_state,
        pepper=active_pepper,
        web_auth=web_auth,
    )
    try:
        assert "skills" not in sys.modules
        store2 = app2.gateways.get(BlobStore)
        if not using_pg:
            for obj_bytes in surviving_objects:
                staged_handle = store2.stage(ws_id, (obj_bytes,))
                store2.promote(staged_handle)
        assert not store2.exists(control_location), "deleted control object must stay absent after restart"
        assert store2.exists(v1_location), "pinned v1 skill blob must remain available after restart"

        with app2.uow_factory(
            RequestMeta("verify-after-restart", Surface.TEST, None, app2.clock.now()), readonly=True
        ) as uow:
            restored_run = uow.repo(RunRepository).get(run.id)
            restored_bundle = uow.repo(ExecutionBundleRepository).get(run.id)
            restored_pin = resolve_pinned_resource(
                uow,
                scope_id=ScopeId(proj_id),
                kind=ResourceKind.SKILL,
                key="review-methodology",
                version="1.0.0",
                digest=skill_v1_digest,
            )
            all_pins = list_pinned_resources(uow, scope_id=ScopeId(proj_id), kind=ResourceKind.SKILL)
            restored_manifest = get_context_manifest(uow, manifest.id)
            manifests_for_run = uow.repo(ContextManifestRepository).list_for_run(run.id)

            assert restored_run.id == run.id
            assert restored_bundle.resource_pins == bundle.resource_pins
            assert restored_bundle.resource_pins[0].digest == skill_v1_digest
            assert restored_pin.id == pinned_v1.id
            assert restored_pin.digest == skill_v1_digest
            assert {str(p.version) for p in all_pins} == {"1.0.0", "2.0.0"}
            assert len(manifests_for_run) == 1
            assert restored_manifest.draft_digest == manifest.draft_digest
            assert restored_manifest.block_texts["d:0"] == skill_v1_body

        # 5. Restarted worker retrieves pinned v1 material from restarted Server A without skills installed
        worker_actor = Actor(worker_principal_id, PrincipalKind.WORKER, "pin-worker")
        worker_client = app2.client(actor=worker_actor, surface=Surface.API)
        with worker_client.open_file_version_content(v1_version_id) as recovered_stream:
            recovered_v1_bytes = recovered_stream.read()
        assert recovered_v1_bytes == skill_v1_bytes
        assert "sha256:" + hashlib.sha256(recovered_v1_bytes).hexdigest() == skill_v1_digest
        assert recovered_v1_bytes != skill_v2_bytes
        # Worker pinned to v1 has no grant for newer catalog version v2
        with pytest.raises(Forbidden):
            worker_client.open_file_version_content(v2_version_id)

        with _live_server(app2) as base_url:
            # Also run a freshly started real Rust orch worker binary (no Python / no skills on PATH)
            repo_id = str(app2.ids.new_id())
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
            captured_prompt = tmp_path / "worker_recovered_prompt.txt"
            prep_json = (
                '{"outcome_kind":"success","outcome":'
                '{"environment_id":"01900000-0000-7000-8000-000000000088","kind":"git_worktree"}}'
            )
            step_json = (
                '{"outcome_kind":"success","outcome":{"step_id":"%s","role_result":{"summary":"v1 pin ok"}},'
                f'"output_manifest":{output_manifest_json}}}'
            )
            stage_script = tmp_path / "pin_recovery_stage.sh"
            stage_script.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                'if [ "$ORCH_STAGE_TYPE" = "prepare_environment" ]; then\n'
                f"  printf '{prep_json}' > \"$ORCH_STAGE_RESULT_PATH\"\n"
                "  exit 0\n"
                "fi\n"
                f'cat "$ORCH_PROMPT_PATH" > "{captured_prompt}"\n'
                f'printf \'{step_json}\' "$ORCH_STEP_ID" > "$ORCH_STAGE_RESULT_PATH"\n',
                encoding="utf-8",
            )
            stage_script.chmod(0o755)

            worker_home = tmp_path / "restarted-worker-home"
            worker_home.mkdir()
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
                    str(ws_id),
                    "--worker-id",
                    str(worker_id),
                    "--host-id",
                    str(host_id),
                    "--runtime",
                    "fake",
                    "--stage-command",
                    str(stage_script),
                ],
                cwd=worker_home,
                env={
                    "HOME": str(worker_home),
                    "XDG_STATE_HOME": str(worker_home / ".local" / "state"),
                    "TMPDIR": str(tmp_path),
                    "PATH": "/bin:/usr/bin",
                },
                capture_output=True,
                text=True,
                timeout=20.0,
                check=False,
            )
            assert worker_proc.returncode == 0, worker_proc.stdout + worker_proc.stderr
            assert captured_prompt.is_file()
            prompt_text = captured_prompt.read_text(encoding="utf-8")
            assert skill_v1_digest in prompt_text
            assert str(v1_version_id) in prompt_text
            with app2.uow_factory(
                RequestMeta("verify-task-accepted", Surface.TEST, None, app2.clock.now()), readonly=True
            ) as uow:
                assert uow.repo(RunTaskRepository).get(tasks[0].id).status is TaskStatus.ACCEPTED
    finally:
        app2.close()


def test_standalone_skills_bundle_install_idempotency_conflict_and_clean_removal(tmp_path: Path) -> None:
    """Verify skills installs planner-skills-bundle cleanly, detects user drift, and removes safely."""
    skills_repo = _discover_sibling_repo("skills", "PLANNER_SKILLS_REPO")
    bundles_dir = tmp_path / "bundles"
    planner_bundle = build_planner_skills_bundle(bundles_dir, bundle_version="0.1.0")
    assert planner_bundle.archive_path is not None
    assert planner_bundle.manifest_path is not None

    uv_bin = shutil.which("uv")
    assert uv_bin is not None
    wheel_dir = tmp_path / "wheel-dir"
    wheel_dir.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    build_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    build_env["UV_OFFLINE"] = "1"
    build_env["UV_PYTHON_DOWNLOADS"] = "never"
    build_res = subprocess.run(
        [uv_bin, "build", "--wheel", "--offline", "--out-dir", str(stage)],
        cwd=skills_repo,
        env=build_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_res.returncode == 0, build_res.stderr
    (built_whl,) = list(stage.glob("academici_skills-*.whl"))
    shutil.copy2(built_whl, wheel_dir / built_whl.name)
    (wheel_dir / "SHA256SUMS").write_text(vrb.generate_sha256sums(wheel_dir), encoding="utf-8")

    venv_dir = tmp_path / "clean-skills-venv"
    vrb.verify_offline_wheel_install(
        wheel_dir,
        distributions=("academici-skills==0.1.0",),
        target_venv=venv_dir,
        expected_imports=("skills",),
    )

    checkout = tmp_path / "user-checkout"
    checkout.mkdir()
    (checkout / "README.md").write_text("user content\n", encoding="utf-8")
    state_dir = tmp_path / "skills-state"

    script = """
import json, sys
from pathlib import Path
from skills.api import apply_target_projection, diff_target_projection, remove_target_projection

checkout = Path(sys.argv[1])
state_dir = Path(sys.argv[2])
bundle = [(Path(sys.argv[3]), Path(sys.argv[4]))]

# 1. Initial apply
_, out1 = apply_target_projection(checkout, "claude_code", bundles=bundle, state_dir=state_dir)
# 2. Idempotent re-apply writes zero files
_, out2 = apply_target_projection(checkout, "claude_code", bundles=bundle, state_dir=state_dir)
# 3. User edits projected file -> drift detected and re-apply without force reports conflict
target_md = checkout / ".claude" / "skills" / "grill-me" / "SKILL.md"
target_md.write_text("# User modified skill\\n", encoding="utf-8")
drift = diff_target_projection(checkout, "claude_code", bundles=bundle, state_dir=state_dir)
_, out_conflict = apply_target_projection(checkout, "claude_code", bundles=bundle, state_dir=state_dir)
# 4. Safe removal preserves user files & user-modified files
rem = remove_target_projection(checkout, "claude_code", state_dir=state_dir)

print(json.dumps({
    "written_1": len(out1.written),
    "written_2": len(out2.written),
    "drift_modified": [entry.relative_path for entry in drift.entries if entry.status == "modified"],
    "conflicts": list(out_conflict.conflicts),
    "removed_count": len(rem.removed),
    "user_readme_intact": (checkout / "README.md").read_text(encoding="utf-8") == "user content\\n",
}))
"""
    proc = subprocess.run(
        [
            str(venv_dir / "bin" / "python"),
            "-I",
            "-c",
            script,
            str(checkout),
            str(state_dir),
            str(planner_bundle.archive_path),
            str(planner_bundle.manifest_path),
        ],
        cwd=checkout,
        env={"HOME": str(tmp_path), "PATH": vrb.build_rustless_path()},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["written_1"] >= 3
    assert result["written_2"] == 0
    assert any(path.endswith("grill-me/SKILL.md") for path in result["drift_modified"])
    assert len(result["conflicts"]) >= 1
    assert result["removed_count"] >= 2
    assert result["user_readme_intact"] is True
    assert (checkout / ".claude" / "skills" / "grill-me" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "# User modified skill\n"
