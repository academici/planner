"""End-to-end Stage MCP bridge security & live VerifyStageAccess suite (A-02, FC-08)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override

import pytest

from planner.bootstrap import App, build_app, build_memory_app
from planner.entrypoints.api import create_app
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.ids import PrincipalId, ProjectId, ScopeId, WorkspaceId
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
from planner.modules.access.public import revoke_principal_tokens
from planner.modules.execution.public import (
    AdhocRequestInput,
    RunRepository,
    RunTaskRepository,
    TaskStatus,
    advance_task,
    begin_stage,
    claim_assignment,
    expire_leases,
    run_adhoc,
)
from planner.modules.workspace.public import CreateProject, CreateWorkspace, RegisterHost, RegisterWorker

pytestmark = [pytest.mark.e2e]

_PEPPER = b"test-e2e-stage-mcp-pepper-32byt!"


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 611) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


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
    repo_root = Path(__file__).resolve().parents[2]
    candidates.extend(
        [
            repo_root.parent / "orch" / "target" / "release" / "orch",
            repo_root.parent / "orch" / "target" / "debug" / "orch",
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


def _ensure_orch_native() -> None:
    try:
        __import__("orch_native")
    except ModuleNotFoundError:
        pass
    else:
        return
    if explicit := os.environ.get("ORCH_NATIVE_SITE"):
        cand = Path(explicit).expanduser().resolve()
        if (cand / "orch_native" / "__init__.py").is_file():
            sys.path.insert(0, str(cand))
            __import__("orch_native")
            return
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
            for dist_info in sorted(archive_root.glob("*/academici_orch-*.dist-info"), reverse=True):
                pkg_dir = dist_info.parent / "orch_native"
                if (pkg_dir / "__init__.py").is_file() and list(pkg_dir.glob("_orch*.so")):
                    sys.path.insert(0, str(dist_info.parent))
                    __import__("orch_native")
                    return
    raise AssertionError("compiled orch_native not found")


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

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    asgi_holder.append(create_app(app, settings={"api.bind": f"127.0.0.1:{port}"}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _http_mcp_post(
    url: str,
    *,
    token: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    all_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=all_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}
        finally:
            exc.close()


def _active_pepper(app: App) -> bytes:
    """Return the active pepper from ``app``'s ``TokenPepperSource``, falling back to ``_PEPPER``."""
    if app.gateways.has(TokenPepperSource):
        return app.gateways.get(TokenPepperSource).pepper()
    return _PEPPER


def _seed_workspace_and_worker(
    app: App, clock: _MutableClock
) -> tuple[PrincipalId, WorkspaceId, ProjectId, Any, Any, Any, str]:
    del clock
    now = app.clock.now()
    owner_id = PrincipalId(app.ids.new_id())
    tag = owner_id.hex[-8:]
    sec = generate_secret(os.urandom)
    with app.uow_factory(RequestMeta("seed", Surface.TEST, None, now), readonly=False) as uow:
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="Stage Owner",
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
                id=TokenId(app.ids.new_id()),
                principal_id=owner_id,
                name="owner",
                kind=TokenKind.PERSONAL,
                prefix=sec.prefix,
                secret_hash=hash_secret(sec, _active_pepper(app)),
                scope_id=None,
                permissions=None,
                expires_at=now + timedelta(days=1),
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
        uow.commit()

    actor = Actor(owner_id, PrincipalKind.HUMAN, "Stage Owner")
    client = app.client(actor=actor, surface=Surface.API)
    ws_id = WorkspaceId(
        cast(Any, client.dispatch(CreateWorkspace(slug=f"mcp-ws-{tag}", title="MCP WS"))).workspace_id
    )
    proj_id = ProjectId(
        cast(
            Any,
            client.dispatch(
                CreateProject(
                    workspace_id=ws_id, slug=f"mcp-proj-{tag}", title="MCP Proj", description="Stage MCP E2E"
                )
            ),
        ).project_id
    )
    host_id = cast(
        Any,
        client.dispatch(
            RegisterHost.from_json({"name": f"mcp-host-{tag}", "platform": {"os": "linux", "arch": "x86_64"}})
        ),
    ).host_id
    worker_res = cast(
        Any,
        client.dispatch(
            RegisterWorker.from_json(
                {
                    "workspace_id": str(ws_id),
                    "host_id": str(host_id),
                    "display_name": "mcp-worker",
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
    return (
        owner_id,
        ws_id,
        proj_id,
        host_id,
        worker_res.worker_id,
        worker_res.principal_id,
        str(worker_res.token_secret),
    )


def _open_e2e_app(clock: _MutableClock, entropy: _StaticEntropy) -> App:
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
        return build_app(
            backend="postgres",
            settings_overrides={
                "storage.backend": "postgres",
                "storage.postgres.dsn": dsn,
                "auth.token_pepper": _PEPPER,
            },
        )
    return build_memory_app(clock=clock, entropy=entropy, pepper=_PEPPER)


def test_http_stage_mcp_rejects_stale_fencing_and_revoked_worker_live() -> None:
    """Verify HTTP Stage MCP rejects stale fencing (409), expired lease (409), and revoked token (401)."""
    _ensure_orch_native()
    clock = _MutableClock(datetime(2026, 12, 16, 5, 0, 0, tzinfo=UTC))
    app = _open_e2e_app(clock=clock, entropy=_StaticEntropy(615))
    try:
        owner_id, ws_id, proj_id, host_id, worker_id, worker_principal_id, worker_token = (
            _seed_workspace_and_worker(app, clock)
        )
        now = app.clock.now()
        with app.uow_factory(RequestMeta("setup-stage", Surface.TEST, None, now), readonly=False) as uow:
            run, _bundle, tasks = run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                created_by=owner_id,
                request=AdhocRequestInput(
                    request_id="mcp-req-1",
                    title="Stage MCP Auth Check",
                    instruction_text="Verify live VerifyStageAccess boundaries",
                    work_kind="research",
                ),
                ids=app.ids,
                now=now,
            )
            # Register ScopeKind.RUN keyed by run.id to match McpSession.refresh()
            uow.repo(ScopeRegistry).create(
                ScopeId(run.id), ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id
            )
            assignment, _lease, _attempt, _task = claim_assignment(
                uow,
                run_id=run.id,
                task_id=tasks[0].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=app.ids,
                now=now,
                lease_ttl_seconds=60,
            )
            decision, _rec, _adv_task = advance_task(
                uow,
                run_id=run.id,
                task_id=tasks[0].id,
                ids=app.ids,
                now=now,
            )
            assert decision.action == "run_stage"
            assert decision.stage_id is not None
            stage = begin_stage(
                uow,
                assignment_id=assignment.id,
                fencing_token=assignment.fencing_token,
                stage_id=decision.stage_id,
                stage_type="prepare_environment" if decision.stage_id == "prepare" else "agent_step",
                round_no=decision.round_no or 1,
                ids=app.ids,
                now=now,
            )
            uow.commit()

        with _live_server(app) as base_url:
            mcp_url = f"{base_url}/api/v1/worker/assignments/{assignment.id}/mcp"
            valid_headers = {
                "X-Orch-Fencing-Token": str(assignment.fencing_token),
                "X-Orch-Attempt-Id": str(assignment.attempt_id),
                "X-Orch-Worker-Id": str(worker_id),
                "X-Orch-Stage-Record-Id": str(stage.id),
            }

            # 1. Valid initialize + tools/list succeed
            st_init, body_init = _http_mcp_post(
                mcp_url,
                token=worker_token,
                headers=valid_headers,
                payload={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert st_init == 200
            assert body_init["result"]["serverInfo"]["name"] == "planner"

            st_list, body_list = _http_mcp_post(
                mcp_url,
                token=worker_token,
                headers=valid_headers,
                payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert st_list == 200
            assert "result" in body_list
            assert isinstance(body_list["result"]["tools"], list)

            # 2. Stale fencing_token rejected with HTTP 409 LEASE_LOST
            stale_headers = {**valid_headers, "X-Orch-Fencing-Token": str(assignment.fencing_token + 5)}
            st_stale, body_stale = _http_mcp_post(
                mcp_url,
                token=worker_token,
                headers=stale_headers,
                payload={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            )
            assert st_stale == 409
            assert body_stale["code"] == "LEASE_LOST"

            # 3. Lease expiry -> subsequent Stage MCP call rejected with HTTP 409 LEASE_LOST
            clock.advance(timedelta(seconds=120))
            expired_now = now + timedelta(seconds=120)
            with app.uow_factory(
                RequestMeta("sweep", Surface.BACKGROUND, None, expired_now), readonly=False
            ) as uow:
                expire_leases(uow, now=expired_now)
                uow.commit()
            st_exp, body_exp = _http_mcp_post(
                mcp_url,
                token=worker_token,
                headers=valid_headers,
                payload={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            )
            assert st_exp == 409
            assert body_exp["code"] == "LEASE_LOST"

            # 4. Revoke worker token mid-run -> rejected immediately with HTTP 401 UNAUTHENTICATED
            with app.uow_factory(
                RequestMeta("revoke", Surface.API, None, app.clock.now()), readonly=False
            ) as uow:
                revoke_principal_tokens(
                    uow, worker_principal_id, by=owner_id, now=app.clock.now(), disable=True
                )
                uow.commit()
            st_rev, body_rev = _http_mcp_post(
                mcp_url,
                token=worker_token,
                headers=valid_headers,
                payload={"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": {}},
            )
            assert st_rev == 401
            assert body_rev["code"] == "UNAUTHENTICATED"
    finally:
        app.close()


def test_orch_worker_stage_mcp_bridge_so_peercred_admits_stage_and_rejects_foreign_pid(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    """Verify real ``orch worker`` Unix-socket Stage MCP bridge admits child PGID and rejects foreign PID."""
    _ensure_orch_native()
    orch_bin = _discover_orch_binary()
    clock = _MutableClock(datetime(2026, 12, 16, 5, 30, 0, tzinfo=UTC))
    app = _open_e2e_app(clock=clock, entropy=_StaticEntropy(620))
    try:
        owner_id, ws_id, proj_id, host_id, worker_id, _wpid, worker_token = _seed_workspace_and_worker(
            app, clock
        )
        now = clock.now()
        with app.uow_factory(RequestMeta("setup-run", Surface.TEST, None, now), readonly=False) as uow:
            run_scope_id = ScopeId(app.ids.new_id())
            uow.repo(ScopeRegistry).create(
                run_scope_id, ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id
            )
            run, _bundle, tasks = run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=run_scope_id,
                created_by=owner_id,
                request=AdhocRequestInput(
                    request_id="mcp-bridge-1",
                    title="Stage MCP Bridge SO_PEERCRED Test",
                    instruction_text="Exercise local Unix socket Stage MCP proxy",
                    work_kind="research",
                ),
                ids=app.ids,
                now=now,
            )
            uow.repo(ScopeRegistry).create(
                ScopeId(run.id), ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id
            )
            uow.commit()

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

        sock_announce = tmp_path / "stage_socket_path.txt"
        proceed_flag = tmp_path / "proceed.flag"
        mcp_output = tmp_path / "mcp_proxy_out.ndjson"
        prep_json = (
            '{"outcome_kind":"success","outcome":'
            '{"environment_id":"01900000-0000-7000-8000-000000000043","kind":"git_worktree"}}'
        )
        mcp_req = (
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\\n'
            '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\\n'
        )
        step_json = (
            '{"outcome_kind":"success","outcome":{"step_id":"%s","role_result":{"summary":"mcp ok"}},'
            f'"output_manifest":{output_manifest_json}}}'
        )
        stage_script = tmp_path / "mcp_stage.sh"
        stage_script.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "$ORCH_STAGE_TYPE" = "prepare_environment" ]; then\n'
            f"  printf '{prep_json}' > \"$ORCH_STAGE_RESULT_PATH\"\n"
            "  exit 0\n"
            "fi\n"
            f'printf "%s" "$ORCH_STAGE_SOCKET" > "{sock_announce}"\n'
            f"printf '{mcp_req}' | \"{orch_bin}\" worker mcp-proxy "
            f'--socket "$ORCH_STAGE_SOCKET" > "{mcp_output}"\n'
            f'while [ ! -f "{proceed_flag}" ]; do sleep 0.05; done\n'
            f'printf \'{step_json}\' "$ORCH_STEP_ID" > "$ORCH_STAGE_RESULT_PATH"\n',
            encoding="utf-8",
        )
        stage_script.chmod(0o755)

        with _live_server(app) as base_url:
            worker_home = tmp_path / "worker-home"
            worker_home.mkdir()
            worker_proc = subprocess.Popen(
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
                    "PATH": os.environ.get("PATH", ""),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if sock_announce.exists() and sock_announce.read_text(encoding="utf-8").strip():
                        break
                    if worker_proc.poll() is not None:
                        out, err = worker_proc.communicate(timeout=2.0)
                        raise AssertionError(
                            f"orch worker exited before Stage MCP socket opened ({worker_proc.returncode}): "
                            f"{out} {err}"
                        )
                    time.sleep(0.05)
                assert sock_announce.exists(), "Stage MCP socket path was never announced"
                stage_socket_path = sock_announce.read_text(encoding="utf-8").strip()

                # Foreign PID (outside stage subprocess PGID) MUST be rejected by SO_PEERCRED
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as foreign:
                    foreign.settimeout(2.0)
                    foreign.connect(stage_socket_path)
                    try:
                        foreign.sendall(b'{"jsonrpc":"2.0","id":99,"method":"initialize","params":{}}\n')
                        reply = foreign.recv(4096)
                    except OSError:
                        reply = b""
                assert reply == b"" or b"error" in reply.lower(), (
                    f"foreign PID must be rejected by SO_PEERCRED, got: {reply!r}"
                )

                proceed_flag.write_text("go\n", encoding="utf-8")
                out, err = worker_proc.communicate(timeout=15.0)
                assert worker_proc.returncode == 0, out + err
                lines = [
                    json.loads(line)
                    for line in mcp_output.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                assert len(lines) == 2
                assert lines[0]["result"]["serverInfo"]["name"] == "planner"
                assert isinstance(lines[1]["result"]["tools"], list)
                assert uow_run_exists(app, run.id, clock.now())
                with app.uow_factory(
                    RequestMeta("chk-task", Surface.TEST, None, clock.now()), readonly=True
                ) as uow:
                    assert uow.repo(RunTaskRepository).get(tasks[0].id).status is TaskStatus.ACCEPTED
            finally:
                proceed_flag.write_text("go\n", encoding="utf-8")
                if worker_proc.poll() is None:
                    worker_proc.terminate()
                    worker_proc.wait(timeout=5.0)
                if worker_proc.stdout is not None:
                    worker_proc.stdout.close()
                if worker_proc.stderr is not None:
                    worker_proc.stderr.close()
    finally:
        app.close()


def test_active_stage_mcp_permission_revocation_returns_403_and_closes_live_bridge(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    """Revoking worker permissions mid-step (active lease) returns 403 and closes live Stage MCP bridge."""
    _ensure_orch_native()
    orch_bin = _discover_orch_binary()
    clock = _MutableClock(datetime(2026, 12, 16, 5, 45, 0, tzinfo=UTC))
    app = _open_e2e_app(clock=clock, entropy=_StaticEntropy(630))
    try:
        owner_id, ws_id, proj_id, host_id, worker_id, worker_principal_id, worker_token = (
            _seed_workspace_and_worker(app, clock)
        )
        now = clock.now()
        with app.uow_factory(RequestMeta("setup-revoke-403", Surface.TEST, None, now), readonly=False) as uow:
            run_scope_id = ScopeId(app.ids.new_id())
            uow.repo(ScopeRegistry).create(
                run_scope_id, ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id
            )
            run, _bundle, tasks = run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=run_scope_id,
                created_by=owner_id,
                request=AdhocRequestInput(
                    request_id="mcp-revoke-403-1",
                    title="Active-step 403 revocation and live bridge close",
                    instruction_text="Verify live Stage MCP closes immediately on 403 before lease TTL",
                    work_kind="research",
                ),
                ids=app.ids,
                now=now,
            )
            uow.repo(ScopeRegistry).create(
                ScopeId(run.id), ScopeKind.RUN, parent=ScopeId(proj_id), workspace_id=ws_id
            )
            uow.commit()

        sock_announce = tmp_path / "revoke_stage_socket.txt"
        first_call_out = tmp_path / "first_call.ndjson"
        second_call_out = tmp_path / "second_call.ndjson"
        second_call_rc = tmp_path / "second_call.rc"
        revoke_flag = tmp_path / "revoked.flag"
        prep_json = (
            '{"outcome_kind":"success","outcome":'
            '{"environment_id":"01900000-0000-7000-8000-000000000044","kind":"git_worktree"}}'
        )
        init_req = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\\n'
        list_req = '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\\n'
        stage_script = tmp_path / "mcp_revoke_stage.sh"
        stage_script.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "$ORCH_STAGE_TYPE" = "prepare_environment" ]; then\n'
            f"  printf '{prep_json}' > \"$ORCH_STAGE_RESULT_PATH\"\n"
            "  exit 0\n"
            "fi\n"
            f'printf "%s" "$ORCH_STAGE_SOCKET" > "{sock_announce}"\n'
            f"printf '{init_req}' | \"{orch_bin}\" worker mcp-proxy "
            f'--socket "$ORCH_STAGE_SOCKET" > "{first_call_out}"\n'
            f'while [ ! -f "{revoke_flag}" ]; do sleep 0.05; done\n'
            "set +e\n"
            f"printf '{list_req}' | \"{orch_bin}\" worker mcp-proxy "
            f'--socket "$ORCH_STAGE_SOCKET" > "{second_call_out}" 2>&1\n'
            f'printf "%s" "$?" > "{second_call_rc}"\n'
            "sleep 30\n",
            encoding="utf-8",
        )
        stage_script.chmod(0o755)

        with _live_server(app) as base_url:
            worker_home = tmp_path / "revoke-worker-home"
            worker_home.mkdir()
            worker_proc = subprocess.Popen(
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
                    "PATH": os.environ.get("PATH", ""),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # 1. Wait until active step succeeds with its first Stage MCP call under a live lease
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if first_call_out.exists() and first_call_out.read_text(encoding="utf-8").strip():
                        break
                    if worker_proc.poll() is not None:
                        out, err = worker_proc.communicate(timeout=2.0)
                        raise AssertionError(f"orch worker exited prematurely: {out} {err}")
                    time.sleep(0.05)
                assert first_call_out.exists(), "first active Stage MCP call did not complete"
                first_resp = json.loads(first_call_out.read_text(encoding="utf-8").splitlines()[0])
                assert first_resp["result"]["serverInfo"]["name"] == "planner"
                stage_socket_path = sock_announce.read_text(encoding="utf-8").strip()
                assert Path(stage_socket_path).exists()

                # Capture active assignment binding BEFORE revoking permissions (lease within TTL)
                from planner.modules.execution.public import AssignmentRepository

                with app.uow_factory(
                    RequestMeta("read-active-assign", Surface.TEST, None, clock.now()), readonly=True
                ) as uow:
                    active_assign = uow.repo(AssignmentRepository).active_for_task(tasks[0].id)
                    assert active_assign is not None

                # 2. Revoke worker workspace membership while token & lease remain active -> HTTP 403
                with app.uow_factory(
                    RequestMeta("revoke-perm-active", Surface.API, None, clock.now()), readonly=False
                ) as uow:
                    uow.repo(MembershipRepository).delete(ScopeId(ws_id), worker_principal_id)
                    uow.commit()

                # Direct HTTP verification proves active lease + valid token + revoked permission yields 403
                st_403, body_403 = _http_mcp_post(
                    f"{base_url}/api/v1/worker/assignments/{active_assign.id}/mcp",
                    token=worker_token,
                    headers={
                        "X-Orch-Fencing-Token": str(active_assign.fencing_token),
                        "X-Orch-Attempt-Id": str(active_assign.attempt_id),
                        "X-Orch-Worker-Id": str(worker_id),
                    },
                    payload={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
                )
                assert st_403 == 403, f"expected HTTP 403 FORBIDDEN on active step, got {st_403}: {body_403}"
                assert body_403["code"] == "FORBIDDEN"

                # 3. Signal the active stage to issue its next MCP call over the live Rust bridge ->
                #    bridge receives 403, closes local Unix socket, and terminates step BEFORE lease TTL
                revoke_flag.write_text("revoked\n", encoding="utf-8")
                close_deadline = time.monotonic() + 10.0
                while time.monotonic() < close_deadline:
                    if not Path(stage_socket_path).exists() and worker_proc.poll() is not None:
                        break
                    time.sleep(0.05)

                assert not Path(stage_socket_path).exists(), (
                    f"local Stage MCP socket must close/unlink on 403 before TTL: {stage_socket_path}"
                )
                assert worker_proc.poll() is not None, (
                    "orch worker must terminate/abort the active stage promptly after 403 before lease TTL"
                )
                if second_call_out.exists():
                    raw_second = second_call_out.read_text(encoding="utf-8").strip()
                    assert '"result"' not in raw_second, (
                        f"revoked active stage must never receive MCP result: {raw_second!r}"
                    )
            finally:
                revoke_flag.write_text("revoked\n", encoding="utf-8")
                if worker_proc.poll() is None:
                    worker_proc.terminate()
                    worker_proc.wait(timeout=5.0)
                if worker_proc.stdout is not None:
                    worker_proc.stdout.close()
                if worker_proc.stderr is not None:
                    worker_proc.stderr.close()
    finally:
        app.close()


def uow_run_exists(app: App, run_id: Any, now: datetime) -> bool:
    with app.uow_factory(RequestMeta("chk", Surface.TEST, None, now), readonly=True) as uow:
        return uow.repo(RunRepository).get(run_id).id == run_id
