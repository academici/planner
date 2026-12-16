"""Integration tests for planner CLI, planner.sdk, HTTP profiles, and all 4 orch compat cases."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import stat
import sys
import threading
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override
from uuid import UUID, uuid4

import pytest

import planner
from planner.bootstrap import App, build_memory_app
from planner.entrypoints.api import create_app
from planner.entrypoints.cli import (
    activate_http_profile,
    app_backend,
    build_parser,
)
from planner.entrypoints.cli import main as cli_main
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import BackendUnavailable, CapabilityUnavailable, NotFound, ValidationFailed
from planner.kernel.ids import PrincipalId, ProjectId, RunId, ScopeId, WorkspaceId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import Role
from planner.modules.access.domain.token import ApiToken, TokenId, TokenKind, generate_secret, hash_secret
from planner.modules.access.ports import MembershipRepository, PrincipalRepository, TokenRepository
from planner.modules.execution.public import (
    DecisionRequest,
    DecisionRequestStatus,
    InboxRepository,
    RunTaskRepository,
)
from planner.modules.planning.domain.specification import SPECIFICATION_URN
from planner.orch_compat import (
    REQUIRED_NATIVE_SYMBOLS,
    OrchArtifactBundle,
    activate_isolated_wheel,
    detect_orch_compatibility,
    ensure_orch,
    remove_planner_orch,
    run_orch_direct,
)
from planner.platform.config.sources.bootstrap import NewProfile
from planner.sdk import (
    CreatePlan,
    CreateProject,
    CreateWorkspace,
    GetDraft,
    GetWorkspace,
    ListProjects,
    ListWorkspaces,
    OpenDraft,
    WhoAmI,
    connect,
    connect_embedded,
)

_PEPPER = b"test-planner-cli-sdk-pepper-32b!"


class _FakeClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 77) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


def _make_fake_orch_binary(target: Path, version: str, *, log_file: Path | None = None) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    log_stmt = ""
    if log_file is not None:
        log_stmt = (
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'version': {version!r}, 'argv': sys.argv[1:]}}) + '\\n')\n"
        )
    script = (
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"{log_stmt}"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        f"    print('orch {version}')\n"
        "    raise SystemExit(0)\n"
        f"print(json.dumps({{'orch_version': {version!r}, 'argv': args}}))\n"
    )
    target.write_text(script, encoding="utf-8")
    target.chmod(0o755)
    return target


def _make_fake_orch_wheel(target_whl: Path, version: str) -> Path:
    target_whl.parent.mkdir(parents=True, exist_ok=True)
    fn_defs = "\n".join(
        f"def {name}(*args, **kwargs):\n    return {{'fn': {name!r}, 'version': {version!r}}}\n"
        for name in REQUIRED_NATIVE_SYMBOLS
    )
    init_code = (
        f'__version__ = "{version}"\n'
        'CONTRACT_VERSION = "v1"\n'
        f"{fn_defs}\n"
        f"__all__ = {list(REQUIRED_NATIVE_SYMBOLS)!r}\n"
    )
    dist_info = f"academici_orch-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: academici-orch\nVersion: {version}\n"
    wheel_meta = "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    with zipfile.ZipFile(target_whl, "w") as archive:
        archive.writestr("orch_native/__init__.py", init_code)
        archive.writestr(f"{dist_info}/METADATA", metadata)
        archive.writestr(f"{dist_info}/WHEEL", wheel_meta)
    return target_whl


def _unpack_wheel_for_env(wheel_path: Path, site_dir: Path) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path) as archive:
        for member in archive.infolist():
            if not member.is_dir():
                dest = site_dir / member.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read(member.filename))


def _seed_owner(app: App) -> tuple[PrincipalId, str]:
    now = app.clock.now()
    owner_id = PrincipalId(app.ids.new_id())
    token_id = TokenId(app.ids.new_id())
    secret = generate_secret(_StaticEntropy(99).bytes)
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
                display_name="CLI Owner",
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
                name="owner-personal",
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


@contextmanager
def _live_asgi_http_server(app: App) -> Generator[str]:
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
            status_holder: list[int] = [500]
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
    asgi_holder.append(create_app(app, settings={"api.bind": f"127.0.0.1:{port}"}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/api/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _run_cli(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    home: Path | None = None,
    app: App | None = None,
    actor: Actor | None = None,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    factory = (lambda _o, _e: app_backend(app, actor)) if app is not None else None
    code = cli_main(
        argv,
        environ=env,
        home=home,
        stdout=out,
        stderr=err,
        backend_factory=factory,
    )
    return code, out.getvalue(), err.getvalue()


def test_cli_and_sdk_work_without_skills_or_skm(tmp_path: Path) -> None:
    """CLI parser, package exports, and SDK run cleanly without skills/skm installed or imported."""
    assert hasattr(planner, "sdk")
    assert hasattr(planner, "orch_compat")
    assert "skills" not in sys.modules
    assert "skm" not in sys.modules

    parser = build_parser()
    help_text = parser.format_help()
    expected_groups = (
        "plan",
        "instance",
        "project",
        "workspace",
        "run",
        "inbox",
        "db",
        "serve",
        "doctor",
        "do",
        "ask",
    )
    for required in expected_groups:
        assert required in help_text
    for excluded in ("skills", "pack", "preset", "integrations"):
        assert f" {excluded} " not in help_text

    pyproject = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    assert 'planner = "planner.entrypoints.cli.main:console_main"' in pyproject

    app = build_memory_app(pepper=_PEPPER)
    owner_id, _ = _seed_owner(app)
    actor = Actor(principal_id=owner_id, kind=PrincipalKind.HUMAN, display_name="CLI Owner")
    with connect_embedded(app=app, actor=actor) as client:
        ws = client.dispatch(
            CreateWorkspace(slug="demo", title="Demo Workspace"),
            idempotency_key=client.new_idempotency_key(),
        )
        assert getattr(ws, "workspace_id", None) is not None
        listed = cast(Any, client.ask(ListWorkspaces()))
        assert len(listed.items) == 1
    app.close()

    code, stdout, _ = _run_cli(["--version"], env={"PATH": os.environ.get("PATH", "")}, home=tmp_path)
    assert code == 0
    assert planner.__version__ in stdout


def test_orch_compat_missing_and_compatible_cases(tmp_path: Path) -> None:
    """Verify matrix case 1 (missing -> offline fail-closed, explicit install) and case 2 (compatible)."""
    artifacts_dir = tmp_path / "artifacts"
    compat_cli_src = _make_fake_orch_binary(artifacts_dir / "orch-0.1.0", "0.1.0")
    compat_whl_src = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.1.0-py3-none-any.whl", "0.1.0")
    compat_bundle = OrchArtifactBundle(
        version="0.1.0", cli_binary=compat_cli_src, wheel_source=compat_whl_src
    )

    state_1 = tmp_path / "state_1"
    report_missing = detect_orch_compatibility(state_dir=state_1, path_env="", python_path=[])
    assert report_missing.matrix_case == "missing"
    assert report_missing.effective_mode == "unavailable"
    assert report_missing.network_used is False

    with pytest.raises(CapabilityUnavailable):
        ensure_orch(state_dir=state_1, path_env="", python_path=[], allow_network=False)
    with pytest.raises(CapabilityUnavailable):
        run_orch_direct(["do", "hello"], state_dir=state_1, path_env="", python_path=[])

    target_bin_1 = tmp_path / "bin_1"
    target_site_1 = tmp_path / "site_1"
    res_1 = ensure_orch(
        state_dir=state_1,
        path_env="",
        python_path=[],
        bin_dir=target_bin_1,
        python_site_dir=target_site_1,
        bundle=compat_bundle,
    )
    assert res_1.action == "installed"
    assert res_1.network_used is False
    assert res_1.report.matrix_case == "compatible"
    assert res_1.report.effective_mode == "external"
    assert (target_bin_1 / "orch").is_file()
    assert (target_site_1 / "orch_native" / "__init__.py").is_file()

    # Case 2: compatible (reuses existing CLI + wheel without downloading or modifying).
    report_compat = detect_orch_compatibility(
        state_dir=state_1, path_env=str(target_bin_1), python_path=[target_site_1]
    )
    assert report_compat.matrix_case == "compatible"
    assert report_compat.effective_mode == "external"
    res_2 = ensure_orch(
        state_dir=state_1, path_env=str(target_bin_1), python_path=[target_site_1], allow_network=False
    )
    assert res_2.action == "reused"
    assert res_2.network_used is False


def test_orch_compat_cli_only_preserves_external_binary(tmp_path: Path) -> None:
    """Verify matrix case 3 (cli_only): installs wheel only and leaves external orch untouched."""
    artifacts_dir = tmp_path / "artifacts"
    compat_whl_src = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.1.0-py3-none-any.whl", "0.1.0")
    compat_bundle = OrchArtifactBundle(version="0.1.0", wheel_source=compat_whl_src)

    state_3 = tmp_path / "state_3"
    ext_bin_3 = tmp_path / "ext_bin_3"
    ext_cli_3 = _make_fake_orch_binary(ext_bin_3 / "orch", "0.1.0")
    ext_bytes_before = ext_cli_3.read_bytes()
    ext_inode_before = ext_cli_3.stat().st_ino
    target_site_3 = tmp_path / "site_3"

    report_cli_only = detect_orch_compatibility(
        state_dir=state_3, path_env=str(ext_bin_3), python_path=[target_site_3]
    )
    assert report_cli_only.matrix_case == "cli_only"
    assert report_cli_only.effective_mode == "cli_only"

    res_3 = ensure_orch(
        state_dir=state_3,
        path_env=str(ext_bin_3),
        python_path=[target_site_3],
        python_site_dir=target_site_3,
        bundle=compat_bundle,
    )
    assert res_3.action == "installed_wheel_only"
    assert res_3.external_cli_untouched is True
    assert ext_cli_3.read_bytes() == ext_bytes_before
    assert ext_cli_3.stat().st_ino == ext_inode_before
    assert res_3.report.matrix_case == "compatible"
    assert res_3.report.effective_mode == "external"


def test_orch_compat_incompatible_isolates_shows_both_versions_and_safe_removal(tmp_path: Path) -> None:
    """Verify matrix case 4: isolates incompatible orch, shows both versions in doctor, safe removal."""
    artifacts_dir = tmp_path / "artifacts"
    compat_whl_src = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.1.0-py3-none-any.whl", "0.1.0")

    state_4 = tmp_path / "state_4"
    ext_bin_4 = tmp_path / "ext_bin_4"
    ext_site_4 = tmp_path / "ext_site_4"
    ext_log_4 = tmp_path / "ext_4.log"
    ext_orch_state = tmp_path / "xdg_state" / "orch"
    ext_orch_state.mkdir(parents=True)
    (ext_orch_state / "journal.sqlite3").write_text("user-orch-data", encoding="utf-8")

    ext_cli_4 = _make_fake_orch_binary(ext_bin_4 / "orch", "0.2.0", log_file=ext_log_4)
    incompat_whl = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.2.0-py3-none-any.whl", "0.2.0")
    _unpack_wheel_for_env(incompat_whl, ext_site_4)
    ext_cli_bytes = ext_cli_4.read_bytes()

    report_incompat = detect_orch_compatibility(
        state_dir=state_4, path_env=str(ext_bin_4), python_path=[ext_site_4]
    )
    assert report_incompat.matrix_case == "incompatible"
    assert report_incompat.effective_mode == "unavailable"

    iso_log_4 = tmp_path / "iso_4.log"
    iso_cli_src = _make_fake_orch_binary(artifacts_dir / "iso-orch-0.1.0", "0.1.0", log_file=iso_log_4)
    iso_bundle = OrchArtifactBundle(version="0.1.0", cli_binary=iso_cli_src, wheel_source=compat_whl_src)

    res_4 = ensure_orch(
        state_dir=state_4,
        path_env=str(ext_bin_4),
        python_path=[ext_site_4],
        bundle=iso_bundle,
    )
    assert res_4.action == "isolated"
    assert res_4.external_cli_untouched is True
    assert ext_cli_4.read_bytes() == ext_cli_bytes
    assert res_4.report.matrix_case == "incompatible"
    assert res_4.report.effective_mode == "isolated"
    assert res_4.report.external_cli is not None
    assert res_4.report.external_cli.version == "0.2.0"
    assert res_4.report.isolated_cli is not None
    assert res_4.report.isolated_cli.version == "0.1.0"

    env_4 = {
        "HOME": str(tmp_path),
        "PATH": str(ext_bin_4),
        "PLANNER_STATE_DIR": str(state_4),
    }
    doc_code, doc_out, _ = _run_cli(["--json", "doctor", "--offline"], env=env_4, home=tmp_path)
    assert doc_code == 0
    doc_payload = json.loads(doc_out)["data"]
    assert doc_payload["orch_compat"]["external_version"] == "0.2.0"
    assert doc_payload["orch_compat"]["isolated_version"] == "0.1.0"
    compat_check = next(c for c in doc_payload["checks"] if c["check_id"] == "orch.compatibility")
    assert "0.2.0" in compat_check["detail"]
    assert "0.1.0" in compat_check["detail"]

    ext_log_4.write_text("", encoding="utf-8")
    do_code, do_out, _ = _run_cli(
        ["--json", "do", "--cwd", str(tmp_path), "fix formatting"],
        env=env_4,
        home=tmp_path,
    )
    assert do_code == 0
    do_payload = json.loads(do_out)["data"]
    assert do_payload["delegated_via"] == "orch"
    assert do_payload["plan_created"] is False
    assert do_payload["cli_version"] == "0.1.0"
    ext_invocations = [json.loads(line) for line in ext_log_4.read_text(encoding="utf-8").splitlines()]
    assert all(inv["argv"] == ["--version"] for inv in ext_invocations)
    iso_invocations = [json.loads(line) for line in iso_log_4.read_text(encoding="utf-8").splitlines()]
    assert any(inv["version"] == "0.1.0" and "do" in inv["argv"] for inv in iso_invocations)

    assert remove_planner_orch(state_4) is True
    assert ext_cli_4.exists()
    assert ext_cli_4.read_bytes() == ext_cli_bytes
    assert (ext_orch_state / "journal.sqlite3").read_text(encoding="utf-8") == "user-orch-data"


def _exercise_http_sdk_client(sdk_client: Any) -> tuple[UUID, UUID, UUID, UUID]:
    who = sdk_client.ask(WhoAmI())
    assert cast(Any, who).principal.display_name == "CLI Owner"
    ws_res = cast(
        Any,
        sdk_client.dispatch(
            CreateWorkspace(slug="alpha", title="Alpha Workspace"),
            idempotency_key=sdk_client.new_idempotency_key(),
        ),
    )
    ws_id = UUID(str(ws_res.workspace_id))
    proj_res = cast(
        Any,
        sdk_client.dispatch(
            CreateProject(workspace_id=ws_id, slug="core", title="Core", description="Main"),
            idempotency_key=sdk_client.new_idempotency_key(),
        ),
    )
    proj_id = UUID(str(proj_res.project_id))
    plan_res = cast(
        Any,
        sdk_client.dispatch(
            CreatePlan(project_id=proj_id, title="Initial Plan"),
            idempotency_key=sdk_client.new_idempotency_key(),
        ),
    )
    plan_id = UUID(str(plan_res.plan_id))
    draft_res = cast(
        Any,
        sdk_client.dispatch(
            OpenDraft(plan_id=plan_id, base="empty"),
            idempotency_key=sdk_client.new_idempotency_key(),
        ),
    )
    draft_id = UUID(str(draft_res.draft_id))
    assert cast(Any, sdk_client.ask(GetWorkspace(workspace_id=ws_id))).slug == "alpha"
    assert len(cast(Any, sdk_client.ask(ListProjects(workspace_id=ws_id))).items) == 1
    assert cast(Any, sdk_client.ask(GetDraft(plan_id=plan_id, draft_id=draft_id))).edit_version == 1
    return ws_id, proj_id, plan_id, draft_id


def test_http_profile_sdk_cli_identity_and_no_offline_fallback(tmp_path: Path) -> None:
    """HTTP profiles verify server identity, operate via HTTP, and return BACKEND_UNAVAILABLE when down."""
    clock = _FakeClock(datetime(2026, 12, 16, 1, 0, 0, tzinfo=UTC))
    app = build_memory_app(clock=clock, entropy=_StaticEntropy(), pepper=_PEPPER)
    _, owner_token = _seed_owner(app)

    token_file = tmp_path / "hub.token"
    token_file.write_text(owner_token + "\n", encoding="utf-8")
    os.chmod(token_file, stat.S_IRUSR | stat.S_IWUSR)

    bootstrap_path = tmp_path / "config" / "planner" / "bootstrap.toml"
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", ""),
        "PLANNER_STATE_DIR": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / "share"),
    }

    with _live_asgi_http_server(app) as endpoint:
        wrong_id = uuid4()
        with pytest.raises(ValidationFailed) as wrong_exc:
            activate_http_profile(
                bootstrap_path,
                NewProfile(
                    name="bad",
                    instance_id=wrong_id,
                    mode="http",
                    database_url=None,
                    endpoint=endpoint,
                    credential=f"secret://file/{token_file}",
                ),
                env,
                tmp_path,
                on_secret=lambda _: None,
                expected=wrong_id,
                allow_loopback_http=True,
            )
        assert wrong_exc.value.code is ErrorCode.CONFIG_INVALID
        assert not bootstrap_path.exists()

        pinned = activate_http_profile(
            bootstrap_path,
            NewProfile(
                name="hub",
                instance_id=app.instance_id,
                mode="http",
                database_url=None,
                endpoint=endpoint,
                credential=f"secret://file/{token_file}",
            ),
            env,
            tmp_path,
            on_secret=lambda _: None,
            expected=app.instance_id,
            allow_loopback_http=True,
        )
        assert pinned.instance_id == app.instance_id

        with connect(profile="hub", config=bootstrap_path, environ=env, home=tmp_path) as sdk_client:
            ws_id, _, plan_id, draft_id = _exercise_http_sdk_client(sdk_client)

        proj_list_argv = [
            "--json",
            "--bootstrap",
            str(bootstrap_path),
            "--instance",
            "hub",
            "project",
            "list",
            "--workspace",
            str(ws_id),
        ]
        code_proj, out_proj, _ = _run_cli(proj_list_argv, env=env, home=tmp_path)
        assert code_proj == 0
        proj_data = json.loads(out_proj)["data"]
        assert len(proj_data["items"]) == 1
        assert proj_data["items"][0]["slug"] == "core"

        code_draft, out_draft, _ = _run_cli(
            [
                "--json",
                "--bootstrap",
                str(bootstrap_path),
                "--instance",
                "hub",
                "plan",
                "draft",
                "show",
                str(plan_id),
                str(draft_id),
            ],
            env=env,
            home=tmp_path,
        )
        assert code_draft == 0
        assert json.loads(out_draft)["data"]["edit_version"] == 1

        code_doc, out_doc, _ = _run_cli(
            ["--json", "--bootstrap", str(bootstrap_path), "--instance", "hub", "doctor"],
            env=env,
            home=tmp_path,
        )
        assert code_doc == 0
        doc_checks = json.loads(out_doc)["data"]["checks"]
        assert any(c["check_id"] == "backend.http" and c["level"] == "ok" for c in doc_checks)

        db_code, db_out, _ = _run_cli(
            ["--json", "--bootstrap", str(bootstrap_path), "--instance", "hub", "db", "status"],
            env=env,
            home=tmp_path,
        )
        assert db_code == 1
        assert json.loads(db_out)["error"]["code"] == ErrorCode.CONFIG_INVALID.value

        serve_code, serve_out, _ = _run_cli(
            ["--json", "--bootstrap", str(bootstrap_path), "--instance", "hub", "serve"],
            env=env,
            home=tmp_path,
        )
        assert serve_code == 1
        assert json.loads(serve_out)["error"]["code"] == ErrorCode.CONFIG_INVALID.value

    # Server is now CLOSED. HTTP profile MUST fail with BACKEND_UNAVAILABLE and NEVER fall back locally!
    with (
        pytest.raises(BackendUnavailable) as down_exc,
        connect(profile="hub", config=bootstrap_path, environ=env, home=tmp_path),
    ):
        pass
    assert down_exc.value.code is ErrorCode.BACKEND_UNAVAILABLE

    down_code, down_out, _ = _run_cli(proj_list_argv, env=env, home=tmp_path)
    assert down_code == 3
    assert json.loads(down_out)["error"]["code"] == ErrorCode.BACKEND_UNAVAILABLE.value

    down_doc_code, down_doc_out, _ = _run_cli(
        ["--json", "--bootstrap", str(bootstrap_path), "--instance", "hub", "doctor"],
        env=env,
        home=tmp_path,
    )
    assert down_doc_code == 3
    assert json.loads(down_doc_out)["error"]["code"] == ErrorCode.BACKEND_UNAVAILABLE.value

    app.close()


def test_embedded_cli_plans_runs_inbox_and_memory(tmp_path: Path) -> None:
    """Exercise embedded CLI commands for workspaces, plans, drafts, runs, inbox, and memory."""
    clock = _FakeClock(datetime(2026, 12, 16, 2, 0, 0, tzinfo=UTC))
    app = build_memory_app(clock=clock, entropy=_StaticEntropy(), pepper=_PEPPER)
    owner_id, _ = _seed_owner(app)
    actor = Actor(principal_id=owner_id, kind=PrincipalKind.HUMAN, display_name="CLI Owner")
    env = {"HOME": str(tmp_path), "PLANNER_STATE_DIR": str(tmp_path / "state")}

    def run_emb(argv: list[str]) -> dict[str, Any]:
        code, stdout, stderr = _run_cli(["--json", *argv], env=env, home=tmp_path, app=app, actor=actor)
        assert code == 0, f"{argv} failed: stdout={stdout} stderr={stderr}"
        return cast(dict[str, Any], json.loads(stdout)["data"])

    ws_id = run_emb(["workspace", "create", "--slug", "ws1", "--title", "WS1"])["workspace_id"]
    proj_id = run_emb(["project", "create", "--workspace", ws_id, "--slug", "p1", "--title", "P1"])[
        "project_id"
    ]
    plan_id = run_emb(["plan", "create", "--project", proj_id, "--title", "Plan A"])["plan_id"]
    draft_id = run_emb(["plan", "draft", "open", plan_id, "--base", "empty"])["draft_id"]

    spec_doc = {
        "schema": SPECIFICATION_URN,
        "title": "Plan A",
        "goal": "Implement module X",
        "phases": [
            {
                "id": str(app.ids.new_id()),
                "key": "P1",
                "title": "Phase 1",
                "goal": "Deliver module X",
                "design_state": "detailed",
            }
        ],
        "items": [
            {
                "id": str(app.ids.new_id()),
                "key": "P1.1",
                "phase": "P1",
                "title": "Item 1",
                "summary": "Build X",
                "why": "Required by test",
                "work_kind": "code",
                "deliverables": ["module X"],
                "reads": [
                    {
                        "kind": "repository_path",
                        "mount": "repo",
                        "path": "src/**",
                        "why": "Read module X context",
                        "required": True,
                    }
                ],
                "scope": {
                    "include": ["Implement module X"],
                    "exclude": ["Unrelated packages"],
                },
                "review": {
                    "mode": "required",
                    "profile": "plan-auditor",
                    "independence": "separate_session",
                    "max_rounds": 3,
                    "covers": ["P1.1"],
                    "required_evidence": ["diff"],
                },
            }
        ],
        "checks": [
            {
                "id": str(app.ids.new_id()),
                "key": "V1",
                "owner": "P1.1",
                "title": "Run pytest",
                "kind": "command",
                "category": "acceptance",
                "required": True,
                "definition": {"argv": ["pytest", "-q"], "cwd": {"mount": "repo", "path": "."}},
            }
        ],
        "units": [
            {
                "id": str(app.ids.new_id()),
                "key": "P1.1/U1",
                "title": "Unit 1",
                "goal": "Write X",
                "unit_kind": "implementation",
                "work_kind": "code",
                "mode": "delegate",
                "write_scope": [{"mount": "repo", "pattern": "src/**"}],
                "checks": ["V1"],
                "instructions_md": "Write code.",
            },
            {
                "id": str(app.ids.new_id()),
                "key": "P1.1/U2",
                "title": "Verify X",
                "goal": "Verify X",
                "unit_kind": "verification",
                "work_kind": "test",
                "mode": "delegate",
                "depends_on": ["P1.1/U1"],
                "write_scope": [{"mount": "repo", "pattern": "tests/**"}],
                "checks": ["V1"],
                "instructions_md": "Verify tests.",
            },
        ],
        "criteria": [
            {
                "id": str(app.ids.new_id()),
                "key": "AC1",
                "owner": "P1.1",
                "statement": "Module X checks pass",
                "verification_mode": "check",
                "checks": ["V1"],
            }
        ],
    }
    doc_file = tmp_path / "spec.json"
    doc_file.write_text(json.dumps(spec_doc), encoding="utf-8")
    saved = run_emb(["plan", "draft", "save", plan_id, draft_id, "--file", str(doc_file)])
    assert saved["edit_version"] == 2
    assert run_emb(["plan", "draft", "show", plan_id, draft_id])["edit_version"] == 2

    run_id = run_emb(["run", "adhoc", "--project", proj_id, "Quick diagnostic task"])["run_id"]
    assert run_emb(["run", "show", run_id])["status"] == "running"
    assert run_emb(["run", "pause", run_id])["status"] == "paused"
    assert run_emb(["run", "resume", run_id])["status"] == "running"
    assert run_emb(["run", "cancel", run_id])["status"] == "cancelled"

    adhoc_run_id = run_emb(["run", "adhoc", "--project", proj_id, "Inbox decision task"])["run_id"]
    req_id = app.ids.new_id()
    meta = RequestMeta("seed-inbox", Surface.BACKGROUND, None, clock.now())
    with app.uow_factory(meta, readonly=False) as uow:
        tasks = uow.repo(RunTaskRepository).list_for_run(RunId(UUID(adhoc_run_id)))
        assert tasks
        uow.repo(InboxRepository).add_request(
            DecisionRequest(
                id=req_id,
                workspace_id=WorkspaceId(UUID(ws_id)),
                project_id=ProjectId(UUID(proj_id)),
                run_id=RunId(UUID(adhoc_run_id)),
                task_id=tasks[0].id,
                prompt="Approve deployment?",
                options=("yes", "no"),
                status=DecisionRequestStatus.OPEN,
                created_at=clock.now(),
                answered_at=None,
                row_version=1,
            )
        )
        uow.commit()

    assert len(run_emb(["inbox", "list", "--run", adhoc_run_id])["items"]) == 1
    shown_req = run_emb(["inbox", "show", str(req_id)])
    assert shown_req["prompt"] == "Approve deployment?"
    ans = run_emb(["inbox", "answer", str(req_id), "--option", "yes", "--rationale", "looks good"])
    assert ans["status"] == "answered"

    profiles = run_emb(["policy", "profiles"])
    assert profiles["profiles"]
    evs = run_emb(["events", "--workspace", ws_id])
    assert evs["items"]

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))

    app.close()


def test_r2_m1_cli_only_default_install_activates_wheel_and_doctor_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 M1: `planner orch install` in cli_only mode without --site-dir activates isolated wheel."""
    from planner import orch_compat as orch_compat_mod

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(orch_compat_mod, "_probe_environment_wheel", lambda *_args, **_kwargs: None)
    artifacts_dir = tmp_path / "artifacts"
    compat_whl_src = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.1.0-py3-none-any.whl", "0.1.0")

    state_dir = tmp_path / "state"
    ext_bin = tmp_path / "ext_bin"
    ext_cli = _make_fake_orch_binary(ext_bin / "orch", "0.1.0")
    ext_bytes_before = ext_cli.read_bytes()
    ext_inode_before = ext_cli.stat().st_ino
    env = {"HOME": str(tmp_path), "PATH": str(ext_bin), "PLANNER_STATE_DIR": str(state_dir)}

    inst_code, inst_out, inst_err = _run_cli(
        [
            "--json",
            "orch",
            "install",
            "--source-wheel",
            str(compat_whl_src),
            "--version",
            "0.1.0",
        ],
        env=env,
        home=tmp_path,
    )
    assert inst_code == 0, f"stdout={inst_out} stderr={inst_err}"
    inst_data = json.loads(inst_out)["data"]
    assert inst_data["action"] == "installed_wheel_only"
    assert inst_data["external_cli_untouched"] is True
    assert ext_cli.read_bytes() == ext_bytes_before
    assert ext_cli.stat().st_ino == ext_inode_before

    report = detect_orch_compatibility(state_dir=state_dir, path_env=str(ext_bin), python_path=[], env=env)
    assert report.matrix_case == "cli_only"
    assert report.effective_mode == "isolated"
    assert report.active_cli_path == ext_cli
    assert report.active_wheel_version == "0.1.0"
    assert report.active_wheel_location is not None

    activated = activate_isolated_wheel(state_dir=state_dir, path_env=str(ext_bin), python_path=[], env=env)
    assert activated == state_dir / "orch-compat" / "isolated" / "site-packages"
    assert str(activated) in sys.path

    doc_code, doc_out, _ = _run_cli(["--json", "doctor", "--offline"], env=env, home=tmp_path)
    assert doc_code == 0
    doc_data = json.loads(doc_out)["data"]
    assert doc_data["orch_compat"]["active_wheel_version"] == "0.1.0"
    compat_check = next(c for c in doc_data["checks"] if c["check_id"] == "orch.compatibility")
    assert compat_check["level"] == "ok"

    reused = ensure_orch(
        state_dir=state_dir, path_env=str(ext_bin), python_path=[], allow_network=False, env=env
    )
    assert reused.action == "reused"


def test_r2_m2_ensure_orch_validates_in_staging_and_detects_real_orch_native_layout(
    tmp_path: Path,
) -> None:
    """R2 M2: Validate artifacts in staging before mutating disk and support no-__version__ layout."""
    artifacts_dir = tmp_path / "artifacts"
    good_cli = _make_fake_orch_binary(artifacts_dir / "orch-0.1.0", "0.1.0")
    good_whl = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.1.0-py3-none-any.whl", "0.1.0")
    bad_cli_020 = _make_fake_orch_binary(artifacts_dir / "orch-0.2.0", "0.2.0")
    bad_whl_020 = _make_fake_orch_wheel(artifacts_dir / "academici_orch-0.2.0-py3-none-any.whl", "0.2.0")

    missing_sym_whl = artifacts_dir / "academici_orch-0.1.0-missing-sym.whl"
    with zipfile.ZipFile(missing_sym_whl, "w") as archive:
        archive.writestr("orch_native/__init__.py", "__version__ = '0.1.0'\ndef select_ready_tasks(): pass\n")
        archive.writestr(
            "academici_orch-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: academici-orch\nVersion: 0.1.0\n",
        )

    missing_ext_whl = artifacts_dir / "academici_orch-0.1.0-cp312-cp312-linux_x86_64.whl"
    with zipfile.ZipFile(missing_ext_whl, "w") as archive:
        fn_defs = "\n".join(f"def {name}(*args, **kwargs): return None\n" for name in REQUIRED_NATIVE_SYMBOLS)
        archive.writestr("orch_native/__init__.py", fn_defs)
        archive.writestr(
            "academici_orch-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: academici-orch\nVersion: 0.1.0\n",
        )
        archive.writestr(
            "academici_orch-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: cp312-abi3-manylinux_2_17_x86_64\n",
        )

    state_dir = tmp_path / "state"
    ensure_orch(
        state_dir=state_dir,
        path_env="",
        python_path=[],
        bundle=OrchArtifactBundle(version="0.1.0", cli_binary=good_cli, wheel_source=good_whl),
    )
    iso_cli = state_dir / "orch-compat" / "isolated" / "bin" / "orch"
    iso_init = state_dir / "orch-compat" / "isolated" / "site-packages" / "orch_native" / "__init__.py"
    cli_bytes_before = iso_cli.read_bytes()
    init_bytes_before = iso_init.read_bytes()

    for bad_bundle in (
        OrchArtifactBundle(version="0.1.0", cli_binary=bad_cli_020, wheel_source=bad_whl_020),
        OrchArtifactBundle(version="0.1.0", cli_binary=good_cli, wheel_source=missing_sym_whl),
        OrchArtifactBundle(version="0.1.0", cli_binary=good_cli, wheel_source=missing_ext_whl),
    ):
        with pytest.raises(ValidationFailed) as exc_info:
            ensure_orch(state_dir=state_dir, path_env="", python_path=[], bundle=bad_bundle)
        assert exc_info.value.code is ErrorCode.CONFIG_INVALID
        assert iso_cli.read_bytes() == cli_bytes_before
        assert iso_init.read_bytes() == init_bytes_before

    # Real orch_native layout without __version__ in __init__.py (version comes from dist-info METADATA).
    ext_bin = tmp_path / "ext_bin"
    _make_fake_orch_binary(ext_bin / "orch", "0.1.0")
    editable_python = tmp_path / "orch-py" / "python"
    (editable_python / "orch_native").mkdir(parents=True)
    real_init_body = "import importlib\n_orch = importlib.import_module('orch_native._orch')\n" + "\n".join(
        f"def {name}(*args, **kwargs): return None\n" for name in REQUIRED_NATIVE_SYMBOLS
    )
    (editable_python / "orch_native" / "__init__.py").write_text(real_init_body, encoding="utf-8")
    dist_site = tmp_path / "venv_site"
    dist_info = dist_site / "academici_orch-0.1.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: academici-orch\nVersion: 0.1.0\n", encoding="utf-8"
    )

    editable_report = detect_orch_compatibility(
        state_dir=tmp_path / "state_editable",
        path_env=str(ext_bin),
        python_path=[editable_python, dist_site],
    )
    assert editable_report.matrix_case == "compatible"
    assert editable_report.effective_mode == "external"
    assert editable_report.environment_wheel is not None
    assert editable_report.environment_wheel.version == "0.1.0"
    assert editable_report.environment_wheel.compatible is True


def test_r2_m3_planner_do_forwards_gate_flags_matching_orch_do(tmp_path: Path) -> None:
    """R2 M3: `planner do` passes `--gate`, `--gate-shell`, `--max-gate-retries` (never `--check`)."""
    ext_bin = tmp_path / "ext_bin"
    _make_fake_orch_binary(ext_bin / "orch", "0.1.0")
    env = {"HOME": str(tmp_path), "PATH": str(ext_bin), "PLANNER_STATE_DIR": str(tmp_path / "state")}

    code, out, err = _run_cli(
        [
            "--json",
            "do",
            "--gate",
            "pytest -q",
            "--gate-shell",
            "--max-gate-retries",
            "2",
            "--dry-run",
            "fix bug",
        ],
        env=env,
        home=tmp_path,
    )
    assert code == 0, f"stdout={out} stderr={err}"
    argv = json.loads(out)["data"]["argv"]
    assert argv[1:] == ["do", "--gate", "pytest -q", "--gate-shell", "--max-gate-retries", "2", "fix bug"]
    assert "--check" not in argv

    bad_code, bad_out, _ = _run_cli(
        ["--json", "do", "--gate-shell", "--dry-run", "fix bug"],
        env=env,
        home=tmp_path,
    )
    assert bad_code == 1
    assert json.loads(bad_out)["error"]["code"] == ErrorCode.SCHEMA_INVALID.value


def test_r2_m4_http_profile_instance_id_pinning_and_shared_machine_store(tmp_path: Path) -> None:
    """R2 M4: Validate instance_id on CLI, reject unpinned HTTP profiles, share pins across profiles."""
    clock = _FakeClock(datetime(2026, 12, 16, 1, 0, 0, tzinfo=UTC))
    app1 = build_memory_app(clock=clock, entropy=_StaticEntropy(10), pepper=_PEPPER)
    app2 = build_memory_app(
        clock=clock, entropy=_StaticEntropy(20), pepper=_PEPPER, instance_id=app1.instance_id
    )
    _, token1 = _seed_owner(app1)
    _, token2 = _seed_owner(app2)

    tok1_file = tmp_path / "tok1"
    tok1_file.write_text(token1 + "\n", encoding="utf-8")
    os.chmod(tok1_file, 0o600)
    tok2_file = tmp_path / "tok2"
    tok2_file.write_text(token2 + "\n", encoding="utf-8")
    os.chmod(tok2_file, 0o600)

    bp_path = tmp_path / "config" / "bootstrap.toml"
    # Deliberately omit PLANNER_STATE_DIR so each profile gets its own state_dir/<name>.
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "")}

    with _live_asgi_http_server(app1) as ep1, _live_asgi_http_server(app2) as ep2:
        # 1a. Missing --instance-id fails with SCHEMA_INVALID before network/persistence.
        c_missing, out_missing, _ = _run_cli(
            [
                "--json",
                "--bootstrap",
                str(bp_path),
                "instance",
                "add",
                "hub1",
                "--mode",
                "http",
                "--api-endpoint",
                ep1,
                "--credential",
                f"secret://file/{tok1_file}",
                "--allow-loopback-http",
            ],
            env=env,
            home=tmp_path,
        )
        assert c_missing == 1
        assert json.loads(out_missing)["error"]["code"] == ErrorCode.SCHEMA_INVALID.value
        assert not bp_path.exists()

        # 1b. Invalid --instance-id fails with SCHEMA_INVALID (not INTERNAL_ERROR).
        c_bad_uuid, out_bad_uuid, _ = _run_cli(
            [
                "--json",
                "--bootstrap",
                str(bp_path),
                "instance",
                "add",
                "hub1",
                "--mode",
                "http",
                "--api-endpoint",
                ep1,
                "--credential",
                f"secret://file/{tok1_file}",
                "--instance-id",
                "not-a-uuid",
                "--allow-loopback-http",
            ],
            env=env,
            home=tmp_path,
        )
        assert c_bad_uuid == 1
        assert json.loads(out_bad_uuid)["error"]["code"] == ErrorCode.SCHEMA_INVALID.value

        # 2. Unpinned HTTP bootstrap without installation_id is rejected by SDK and CLI.
        unpinned_bp = tmp_path / "unpinned.toml"
        unpinned_bp.write_text(
            'schema = "urn:planner:bootstrap:v1"\n'
            f'instance_id = "{app1.instance_id}"\n'
            '[access]\nmode = "http"\n'
            f'[api]\nendpoint = "{ep1}"\ncredential = "secret://file/{tok1_file}"\n',
            encoding="utf-8",
        )
        with (
            pytest.raises(ValidationFailed) as unpinned_exc,
            connect(config=unpinned_bp, environ=env, home=tmp_path),
        ):
            pass
        assert unpinned_exc.value.code is ErrorCode.CONFIG_INVALID

        # 3. Adding hub1 then hub2 with same instance_id on different origin without PLANNER_STATE_DIR fails.
        c_ok, out_ok, err_ok = _run_cli(
            [
                "--json",
                "--bootstrap",
                str(bp_path),
                "instance",
                "add",
                "hub1",
                "--mode",
                "http",
                "--api-endpoint",
                ep1,
                "--credential",
                f"secret://file/{tok1_file}",
                "--instance-id",
                str(app1.instance_id),
                "--allow-loopback-http",
            ],
            env=env,
            home=tmp_path,
        )
        assert c_ok == 0, f"stdout={out_ok} stderr={err_ok}"

        c_rebind, out_rebind, _ = _run_cli(
            [
                "--json",
                "--bootstrap",
                str(bp_path),
                "instance",
                "add",
                "hub2",
                "--mode",
                "http",
                "--api-endpoint",
                ep2,
                "--credential",
                f"secret://file/{tok2_file}",
                "--instance-id",
                str(app2.instance_id),
                "--allow-loopback-http",
            ],
            env=env,
            home=tmp_path,
        )
        assert c_rebind == 1
        assert json.loads(out_rebind)["error"]["code"] == ErrorCode.CONFIG_INVALID.value

    app1.close()
    app2.close()


def test_r2_m5_project_use_preserves_current_instance_and_http_slug_resolution(tmp_path: Path) -> None:
    """R2 M5: `project use` preserves `current_instance` in cli-state.json and resolves slugs over HTTP."""
    clock = _FakeClock(datetime(2026, 12, 16, 1, 0, 0, tzinfo=UTC))
    app = build_memory_app(clock=clock, entropy=_StaticEntropy(30), pepper=_PEPPER)
    _, owner_token = _seed_owner(app)
    token_file = tmp_path / "hub.token"
    token_file.write_text(owner_token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)

    bp_path = tmp_path / "bootstrap.toml"
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", ""),
        "PLANNER_STATE_DIR": str(tmp_path / "state"),
        "XDG_STATE_HOME": str(tmp_path / "xdg_state"),
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
    }

    with _live_asgi_http_server(app) as endpoint:
        activate_http_profile(
            bp_path,
            NewProfile(
                name="hub",
                instance_id=app.instance_id,
                mode="http",
                database_url=None,
                endpoint=endpoint,
                credential=f"secret://file/{token_file}",
            ),
            env,
            tmp_path,
            on_secret=lambda _: None,
            expected=app.instance_id,
            allow_loopback_http=True,
        )
        with connect(profile="hub", config=bp_path, environ=env, home=tmp_path) as client:
            ws = cast(
                Any,
                client.dispatch(
                    CreateWorkspace(slug="ws1", title="Workspace One"),
                    idempotency_key=client.new_idempotency_key(),
                ),
            )
            proj = cast(
                Any,
                client.dispatch(
                    CreateProject(
                        workspace_id=ws.workspace_id,
                        slug="p1",
                        title="Project One",
                        description="Main",
                    ),
                    idempotency_key=client.new_idempotency_key(),
                ),
            )

        use_code, use_out, use_err = _run_cli(
            ["--json", "--bootstrap", str(bp_path), "use", "hub", "--global"],
            env=env,
            home=tmp_path,
        )
        assert use_code == 0, f"stdout={use_out} stderr={use_err}"

        ws_code, ws_out, ws_err = _run_cli(
            ["--json", "--bootstrap", str(bp_path), "--instance", "hub", "workspace", "show", "ws1"],
            env=env,
            home=tmp_path,
        )
        assert ws_code == 0, f"stdout={ws_out} stderr={ws_err}"
        assert json.loads(ws_out)["data"]["workspace_id"] == str(ws.workspace_id)

        ps_code, ps_out, ps_err = _run_cli(
            ["--json", "--bootstrap", str(bp_path), "--instance", "hub", "project", "show", "ws1/p1"],
            env=env,
            home=tmp_path,
        )
        assert ps_code == 0, f"stdout={ps_out} stderr={ps_err}"
        assert json.loads(ps_out)["data"]["project_id"] == str(proj.project_id)

        pu_code, pu_out, pu_err = _run_cli(
            ["--json", "--bootstrap", str(bp_path), "project", "use", "ws1/p1"],
            env=env,
            home=tmp_path,
        )
        assert pu_code == 0, f"stdout={pu_out} stderr={pu_err}"

        cli_state_file = Path(env["XDG_STATE_HOME"]) / "planner" / "cli-state.json"
        cli_state = json.loads(cli_state_file.read_text(encoding="utf-8"))
        assert cli_state["current_instance"] == "hub"
        assert cli_state["workspace_id"] == str(ws.workspace_id)
        assert cli_state["project_id"] == str(proj.project_id)

        # Bare project slug + default selected instance/workspace from cli-state.json also works over HTTP.
        bare_code, bare_out, bare_err = _run_cli(
            ["--json", "--bootstrap", str(bp_path), "project", "show", "p1"],
            env=env,
            home=tmp_path,
        )
        assert bare_code == 0, f"stdout={bare_out} stderr={bare_err}"
        assert json.loads(bare_out)["data"]["project_id"] == str(proj.project_id)

    app.close()
