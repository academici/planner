"""End-to-end 3-node A/B/C resilience suite: disconnects, lease expiry, restart & recovery (FC-08)."""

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
import urllib.error
import urllib.request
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
from planner.entrypoints.cli import main as cli_main
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import BackendUnavailable
from planner.kernel.gateways import GatewayTable
from planner.kernel.ids import HostId, PrincipalId, ProjectId, ScopeId, ToolIntentId, WorkerId, WorkspaceId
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
from planner.modules.execution.public import (
    AdhocRequestInput,
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    AttemptState,
    RunRepository,
    RunStatus,
    RunTaskRepository,
    TaskStatus,
    advance_task,
    begin_stage,
    claim_assignment,
    expire_leases,
    run_adhoc,
    schedule_ready_tasks,
)
from planner.modules.policy.domain.tool_intent import IntentState
from planner.modules.policy.generated.commands import (
    ApproveIntent,
    EffectKind,
    ProposeIntent,
    RecordIntentOutcome,
    StartIntentExecution,
)
from planner.modules.policy.ports import ToolIntentRepository
from planner.platform.config.bootstrap import WebAuthConfig
from planner.sdk import CreateProject, CreateWorkspace, ListProjects, WhoAmI
from planner.sdk import connect as sdk_connect

pytestmark = [pytest.mark.e2e]

_PEPPER = b"test-e2e-abc-resilience-32bytes!"


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 501) -> None:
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


def _require_pg_dsn_if_requested() -> str | None:
    """When ``PLANNER_REQUIRE_PG=1`` (FC-08), verify PostgreSQL 16+ and return the DSN."""
    if os.environ.get("PLANNER_REQUIRE_PG") != "1":
        return None
    dsn = os.environ.get("PLANNER_TEST_DATABASE_URL") or os.environ.get("PLANNER_DATABASE_URL")
    assert dsn, "PLANNER_REQUIRE_PG=1 requires PLANNER_TEST_DATABASE_URL or PLANNER_DATABASE_URL"
    import psycopg  # type: ignore[import-not-found]

    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("SHOW server_version_num")
        row = cur.fetchone()
        assert row is not None, "PostgreSQL server_version_num returned no row"
        assert int(row[0]) >= 160000, f"PostgreSQL 16+ required, got {row}"
    return dsn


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
    """Open either a real PostgreSQL-backed ``App`` (FC-08) or a fast in-memory ``App``.

    In ``PLANNER_REQUIRE_PG=1`` mode this NEVER falls back to ``build_memory_app`` and NEVER
    transfers in-memory state across restarts; state must persist in PostgreSQL via ``dsn``.
    """
    pg_dsn = _require_pg_dsn_if_requested()
    if pg_dsn is not None:
        settings_overrides: dict[str, Any] = {
            "storage.backend": "postgres",
            "storage.postgres.dsn": pg_dsn,
        }
        if instance_id is not None:
            settings_overrides["instance_id"] = str(instance_id)
        pg_app = build_app(backend="postgres", web_auth=web_auth, settings_overrides=settings_overrides)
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


def _parse_sse_events(raw_sse: bytes) -> list[dict[str, Any]]:
    """Parse SSE frames into ``{'id': int, 'event': str, 'data': dict}`` entries."""
    events: list[dict[str, Any]] = []
    cur_id: int | None = None
    cur_event: str | None = None
    data_lines: list[str] = []
    for line in raw_sse.decode("utf-8").splitlines():
        if not line:
            if cur_id is not None and data_lines:
                events.append(
                    {
                        "id": cur_id,
                        "event": cur_event or "message",
                        "data": json.loads("\n".join(data_lines)),
                    }
                )
            cur_id = None
            cur_event = None
            data_lines = []
            continue
        if line.startswith("id:"):
            raw_id = line.removeprefix("id:").strip()
            if raw_id.isdigit():
                cur_id = int(raw_id)
        elif line.startswith("event:"):
            cur_event = line.removeprefix("event:").strip()
        elif line.startswith("data:"):
            data_lines.append(line.removeprefix("data:").strip())
    if cur_id is not None and data_lines:
        events.append(
            {
                "id": cur_id,
                "event": cur_event or "message",
                "data": json.loads("\n".join(data_lines)),
            }
        )
    return events


@contextmanager
def _live_server(
    app: App,
    *,
    port: int = 0,
    settings: dict[str, Any] | None = None,
) -> Generator[tuple[str, str, int]]:
    asgi_holder: list[Any] = []

    class _ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True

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

    server = _ReusableServer(("127.0.0.1", port), _Handler)
    actual_port = int(server.server_address[1])
    cfg: dict[str, Any] = {"api.bind": f"127.0.0.1:{actual_port}"}
    if settings:
        cfg.update(settings)
    asgi_holder.append(create_app(app, settings=cfg))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{actual_port}"
        yield base, f"{base}/api/v1", actual_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()


def _seed_owner(app: App) -> tuple[PrincipalId, str]:
    now = app.clock.now()
    owner_id = PrincipalId(app.ids.new_id())
    secret = generate_secret(_StaticEntropy(505).bytes)
    with app.uow_factory(RequestMeta("seed-owner", Surface.TEST, None, now), readonly=False) as uow:
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="ABC Owner",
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
                name="abc-owner",
                kind=TokenKind.PERSONAL,
                prefix=secret.prefix,
                secret_hash=hash_secret(secret, _active_pepper(app)),
                scope_id=None,
                permissions=None,
                expires_at=now + timedelta(days=7),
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
    return owner_id, str(secret)


def test_worker_disconnect_lease_expiry_fencing_bump_and_late_409_rejection() -> None:
    """Worker C loses lease -> LeaseSweeper bumps fencing_epoch -> late calls receive 409 LEASE_LOST."""
    _ensure_orch_native()

    clock = _MutableClock(datetime(2026, 12, 16, 6, 0, 0, tzinfo=UTC))
    app, _using_pg = _open_e2e_app(clock=clock, entropy=_StaticEntropy(510))
    try:
        owner_id, owner_token = _seed_owner(app)
        with _live_server(app) as (base_url, api_url, _port):
            token_hdr = {"Authorization": f"Bearer {owner_token}"}
            st_ws, raw_ws = _http_req(
                f"{api_url}/workspaces",
                method="POST",
                headers=token_hdr,
                body={"slug": "resil-ws", "title": "Resilience WS"},
            )
            assert st_ws == 201
            ws_id = WorkspaceId(UUID(json.loads(raw_ws)["workspace_id"]))

            st_pr, raw_pr = _http_req(
                f"{api_url}/projects",
                method="POST",
                headers=token_hdr,
                body={
                    "workspace_id": str(ws_id),
                    "slug": "resil-proj",
                    "title": "Resilience Proj",
                    "description": "Lease expiry and late 409 check",
                },
            )
            assert st_pr == 201
            proj_id = ProjectId(UUID(json.loads(raw_pr)["project_id"]))

            st_h, raw_h = _http_req(
                f"{api_url}/hosts",
                method="POST",
                headers=token_hdr,
                body={"name": "worker-c", "platform": {"os": "linux", "arch": "x86_64"}},
            )
            assert st_h == 201
            host_id = HostId(UUID(json.loads(raw_h)["host_id"]))

            st_w, raw_w = _http_req(
                f"{api_url}/workers",
                method="POST",
                headers=token_hdr,
                body={
                    "workspace_id": str(ws_id),
                    "host_id": str(host_id),
                    "display_name": "worker-c-1",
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
            w_doc = json.loads(raw_w)
            worker_id = WorkerId(UUID(w_doc["worker_id"]))
            worker_token = w_doc["token_secret"]

            with app.uow_factory(
                RequestMeta("start-run", Surface.TEST, None, clock.now()), readonly=False
            ) as uow:
                run, _bundle, tasks = run_adhoc(
                    uow,
                    workspace_id=ws_id,
                    project_id=proj_id,
                    scope_id=ScopeId(proj_id),
                    created_by=owner_id,
                    request=AdhocRequestInput(
                        request_id="resil-lease-1",
                        title="Lease Expiry Resilience",
                        instruction_text="Verify fencing bump rejects late worker",
                        work_kind="research",
                    ),
                    ids=app.ids,
                    now=clock.now(),
                )
                task = tasks[0]
                assignment, _lease, _attempt, _claimed = claim_assignment(
                    uow,
                    run_id=run.id,
                    task_id=task.id,
                    worker_id=worker_id,
                    host_id=host_id,
                    ids=app.ids,
                    now=clock.now(),
                    lease_ttl_seconds=30,
                )
                decision, _rec, _adv = advance_task(
                    uow,
                    run_id=run.id,
                    task_id=task.id,
                    ids=app.ids,
                    now=clock.now(),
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
                    now=clock.now(),
                )
                uow.commit()

            stale_fencing = assignment.fencing_token
            # Worker C disconnects -> lease expires -> LeaseSweeper bumps fencing_epoch
            clock.advance(timedelta(seconds=60))
            with app.uow_factory(
                RequestMeta("sweep", Surface.BACKGROUND, None, clock.now()), readonly=False
            ) as uow:
                expired_count = expire_leases(uow, now=clock.now())
                assert expired_count >= 1
                refreshed_task = uow.repo(RunTaskRepository).get(task.id)
                refreshed_assign = uow.repo(AssignmentRepository).get(assignment.id)
                assert refreshed_assign.state is AssignmentState.EXPIRED
                assert refreshed_task.fencing_epoch > stale_fencing
                assert refreshed_task.status is TaskStatus.READY
                uow.commit()

            w_hdr = {"Authorization": f"Bearer {worker_token}"}
            # Late RenewLease from disconnected C -> 409 LEASE_LOST
            st_hb, raw_hb = _http_req(
                f"{base_url}/api/v1/worker/assignments/{assignment.id}/heartbeat",
                method="POST",
                headers=w_hdr,
                body={"fencing_token": stale_fencing},
            )
            assert st_hb == 409
            assert json.loads(raw_hb)["code"] == "LEASE_LOST"

            # Late RecordStageResult from disconnected C -> 409 LEASE_LOST
            st_res, raw_res = _http_req(
                f"{base_url}/api/v1/worker/assignments/{assignment.id}/stages/{stage.id}/result",
                method="POST",
                headers=w_hdr,
                body={
                    "fencing_token": stale_fencing,
                    "stage_id": "prepare",
                    "outcome_kind": "success",
                    "outcome": {"environment_id": "01900000-0000-7000-8000-000000000099"},
                },
            )
            assert st_res == 409
            assert json.loads(raw_res)["code"] == "LEASE_LOST"
    finally:
        app.close()


def test_server_a_restart_preserves_state_and_client_b_never_falls_back_to_local(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    """Server A restarts; Client B fails closed while A is down, then reconciles open intent & SSE."""
    _ensure_orch_native()

    clock = _MutableClock(datetime(2026, 12, 16, 6, 30, 0, tzinfo=UTC))
    app1, using_pg = _open_e2e_app(clock=clock, entropy=_StaticEntropy(520))
    owner_id, owner_token = _seed_owner(app1)
    owner_actor = Actor(owner_id, PrincipalKind.HUMAN, "ABC Owner")

    client_home = tmp_path / "client-b-home"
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

    # Phase 1: Server A up, Client B creates workspace & project, and leaves an unclosed EXECUTING intent
    with _live_server(app1) as (_base, api_url, port):
        rc = cli_main(
            [
                "instance",
                "add",
                "hub-a",
                "--mode",
                "http",
                "--api-endpoint",
                api_url,
                "--instance-id",
                str(app1.instance_id),
                "--credential",
                f"secret://file/{token_file}",
                "--allow-loopback-http",
            ],
            environ=cli_env,
            home=client_home,
        )
        assert rc == 0

        with sdk_connect(profile="hub-a", environ=cli_env, home=client_home) as client_b:
            assert cast(Any, client_b.ask(WhoAmI())).principal.principal_id == owner_id
            ws_id = WorkspaceId(
                cast(
                    Any,
                    client_b.dispatch(
                        CreateWorkspace(slug="restart-ws", title="Restart WS"),
                        idempotency_key=client_b.new_idempotency_key(),
                    ),
                ).workspace_id
            )
            proj_id = ProjectId(
                cast(
                    Any,
                    client_b.dispatch(
                        CreateProject(
                            workspace_id=ws_id,
                            slug="restart-proj",
                            title="Restart Proj",
                            description="Persists across A restart",
                        ),
                        idempotency_key=client_b.new_idempotency_key(),
                    ),
                ).project_id
            )

        # Open an in-flight side-effect intent (EXECUTING) right before Server A restarts
        proposed = cast(
            Any,
            app1.bus.dispatch(
                ProposeIntent(
                    scope_id=proj_id,
                    subject_ref="task:restart-reconcile",
                    kind=EffectKind.GIT_COMMIT,
                    args={
                        "repository_id": "01900000-0000-7000-8000-000000000101",
                        "branch": "refs/heads/feature/restart-reconcile",
                        "parent_commit": "1" * 40,
                        "tree_digest": "sha256:" + ("2" * 64),
                    },
                    reason="Verify open intent survives Server A restart and is reconciled",
                ),
                actor=owner_actor,
                meta=RequestMeta("propose-open-intent", Surface.API, None, clock.now()),
            ),
        )
        open_intent_id = ToolIntentId(proposed.intent_id)
        with app1.uow_factory(
            RequestMeta("read-proposed", Surface.TEST, None, clock.now()), readonly=True
        ) as uow:
            intent_row = uow.repo(ToolIntentRepository).get(open_intent_id)
            intent_args_digest = intent_row.args_digest
            intent_row_ver = intent_row.row_version
        if intent_row.state is IntentState.PROPOSED:
            app1.bus.dispatch(
                ApproveIntent(
                    intent_id=open_intent_id,
                    expected_row_version=intent_row_ver,
                    args_digest=intent_args_digest,
                    ttl_seconds=600,
                    single_use=True,
                    reason="Approve for restart reconciliation test",
                ),
                actor=owner_actor,
                meta=RequestMeta("approve-open-intent", Surface.API, None, clock.now()),
            )
        app1.bus.dispatch(
            StartIntentExecution(intent_id=open_intent_id, args_digest=intent_args_digest),
            actor=owner_actor,
            meta=RequestMeta("start-open-intent", Surface.API, None, clock.now()),
        )

        # Client B snapshots its SSE cursor BEFORE Server A shuts down
        st_pre_sse, raw_pre_sse = _http_req(
            f"{api_url}/events?workspace_id={ws_id}&snapshot=true",
            headers={"Authorization": f"Bearer {owner_token}", "Last-Event-ID": "0"},
        )
        assert st_pre_sse == 200
        pre_events = _parse_sse_events(raw_pre_sse)
        assert pre_events, "expected domain events recorded before Server A restart"
        cursor_before_restart = max(ev["id"] for ev in pre_events)

    # In PG16 mode, never pass in-memory state; app2 must read committed state directly from PostgreSQL
    memory_snapshot = None if using_pg else (app1.backend.committed if app1.backend is not None else None)
    instance_id = app1.instance_id
    active_pepper = _active_pepper(app1)
    web_auth = app1.web_auth
    app1.close()

    # Phase 2: Server A is down -> Client B MUST fail closed (never silently switch to local mode)
    with (
        pytest.raises(BackendUnavailable) as down_exc,
        sdk_connect(profile="hub-a", environ=cli_env, home=client_home),
    ):
        pass
    assert down_exc.value.code is ErrorCode.BACKEND_UNAVAILABLE

    # Phase 3: Server A restarts on same port -> Client B reconnects, reconciles open intent & catches up SSE
    app2, _ = _open_e2e_app(
        clock=clock,
        entropy=_StaticEntropy(530),
        instance_id=instance_id,
        memory_state=memory_snapshot,
        pepper=active_pepper,
        web_auth=web_auth,
    )
    try:
        with _live_server(app2, port=port) as (_base2, api_url2, _port2):
            with sdk_connect(profile="hub-a", environ=cli_env, home=client_home) as client_b:
                projects = cast(Any, client_b.ask(ListProjects(workspace_id=ws_id)))
                assert len(projects.items) == 1
                assert projects.items[0].project_id == proj_id

            # Verify open intent survived restart in EXECUTING state and reconcile it cleanly
            with app2.uow_factory(
                RequestMeta("check-open-intent", Surface.TEST, None, clock.now()), readonly=True
            ) as uow:
                persisted_intent = uow.repo(ToolIntentRepository).get(open_intent_id)
                assert persisted_intent.state is IntentState.EXECUTING

            app2.bus.dispatch(
                RecordIntentOutcome(
                    intent_id=open_intent_id,
                    outcome="outcome_unknown",
                    receipt={"reconciled_after_restart": True, "source": "recovery-check"},
                ),
                actor=owner_actor,
                meta=RequestMeta("reconcile-open-intent", Surface.API, None, clock.now()),
            )
            with app2.uow_factory(
                RequestMeta("verify-reconciled", Surface.TEST, None, clock.now()), readonly=True
            ) as uow:
                reconciled_intent = uow.repo(ToolIntentRepository).get(open_intent_id)
                assert reconciled_intent.state is IntentState.OUTCOME_UNKNOWN

            # Verify SSE cursor recovery delivers the post-restart reconciliation event strictly after cursor
            st_sse, raw_sse = _http_req(
                f"{api_url2}/events?workspace_id={ws_id}&snapshot=true",
                headers={
                    "Authorization": f"Bearer {owner_token}",
                    "Last-Event-ID": str(cursor_before_restart),
                },
            )
            assert st_sse == 200
            assert b"retry:" in raw_sse
            post_events = _parse_sse_events(raw_sse)
            assert post_events, "expected reconciliation event after Last-Event-ID cursor"
            assert all(ev["id"] > cursor_before_restart for ev in post_events)
            assert any(str(open_intent_id) in json.dumps(ev["data"]) for ev in post_events)
    finally:
        app2.close()


def test_full_three_node_abc_cycle_with_real_orch_binary_and_protocol_gate(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    """Full 3-node A (HTTP) + B (CLI/SDK) + C (real orch binary) with B offline SSE catch-up."""
    _ensure_orch_native()
    orch_bin = _discover_orch_binary()

    clock = _MutableClock(datetime(2026, 12, 16, 7, 0, 0, tzinfo=UTC))
    app, _using_pg = _open_e2e_app(clock=clock, entropy=_StaticEntropy(540))
    try:
        owner_id, owner_token = _seed_owner(app)
        with _live_server(app, settings={"api.min_client_version": "0.1.0"}) as (base_url, api_url, _port):
            # Node B registers workspace, project, host, worker
            token_hdr = {"Authorization": f"Bearer {owner_token}"}
            _, raw_ws = _http_req(
                f"{api_url}/workspaces",
                method="POST",
                headers=token_hdr,
                body={"slug": "abc-e2e-ws", "title": "ABC E2E"},
            )
            ws_id = WorkspaceId(UUID(json.loads(raw_ws)["workspace_id"]))
            _, raw_pr = _http_req(
                f"{api_url}/projects",
                method="POST",
                headers=token_hdr,
                body={
                    "workspace_id": str(ws_id),
                    "slug": "abc-e2e-proj",
                    "title": "ABC E2E Proj",
                    "description": "3-node E2E",
                },
            )
            proj_id = ProjectId(UUID(json.loads(raw_pr)["project_id"]))
            _, raw_h = _http_req(
                f"{api_url}/hosts",
                method="POST",
                headers=token_hdr,
                body={"name": "node-c", "platform": {"os": "linux", "arch": "x86_64"}},
            )
            host_id = json.loads(raw_h)["host_id"]
            _, raw_w = _http_req(
                f"{api_url}/workers",
                method="POST",
                headers=token_hdr,
                body={
                    "workspace_id": str(ws_id),
                    "host_id": str(host_id),
                    "display_name": "node-c-worker",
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
            w_doc = json.loads(raw_w)

            with app.uow_factory(RequestMeta("start", Surface.API, None, clock.now()), readonly=False) as uow:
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
                        request_id="abc-e2e-1",
                        title="Full 3-node E2E Run",
                        instruction_text="Execute on standalone orch worker binary",
                        work_kind="docs",
                        write_scope=("README.md",),
                    ),
                    ids=app.ids,
                    now=clock.now(),
                )
                uow.commit()

            # B1: Canonical Rust ClaimAssignmentRequest WITHOUT Planner-Client-Version header must reject
            # incompatible worker_version (0.0.9 and 0.2.0) and leave the ready task unclaimed in queue
            for idx, bad_ver in enumerate(("0.0.9", "0.2.0"), start=1):
                st_bad_w, raw_bad_w = _http_req(
                    f"{api_url}/worker/assignments/claim",
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {w_doc['token_secret']}",
                        "Idempotency-Key": f"abc-bad-worker-ver-{idx}",
                    },
                    body={
                        "worker_id": str(w_doc["worker_id"]),
                        "host_id": str(host_id),
                        "workspace_id": str(ws_id),
                        "lease_ttl_seconds": 60,
                        "offer": {
                            "runtimes": ["fake"],
                            "isolation_profiles": ["worktree"],
                            "max_concurrency": 1,
                            "labels": [],
                        },
                        "worker_version": bad_ver,
                    },
                )
                assert st_bad_w in {422, 426}, (
                    f"expected worker_version rejection for {bad_ver!r}, got {st_bad_w}: {raw_bad_w!r}"
                )
                assert "assignment_id" not in json.loads(raw_bad_w)
                with app.uow_factory(
                    RequestMeta(f"abc-queued-{idx}", Surface.TEST, None, clock.now()), readonly=True
                ) as uow:
                    assert uow.repo(RunTaskRepository).get(tasks[0].id).status is TaskStatus.READY
                    assert uow.repo(AssignmentRepository).active_for_task(tasks[0].id) is None

            # M5: Client B records its SSE cursor and disconnects BEFORE Worker C runs the step
            st_b_before, raw_b_before = _http_req(
                f"{api_url}/events?workspace_id={ws_id}&snapshot=true",
                headers={"Authorization": f"Bearer {owner_token}", "Last-Event-ID": "0"},
            )
            assert st_b_before == 200
            b_events_before = _parse_sse_events(raw_b_before)
            b_saved_cursor = max((ev["id"] for ev in b_events_before), default=0)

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

            prep_json = (
                '{"outcome_kind":"success","outcome":'
                '{"environment_id":"01900000-0000-7000-8000-000000000077","kind":"git_worktree"}}'
            )
            step_json = (
                '{"outcome_kind":"success","outcome":{"step_id":"%s","role_result":{"summary":"abc e2e ok"}},'
                f'"output_manifest":{output_manifest_json}}}'
            )
            stage_script = tmp_path / "abc_stage.sh"
            stage_script.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                'if [ "$ORCH_STAGE_TYPE" = "prepare_environment" ]; then\n'
                f"  printf '{prep_json}' > \"$ORCH_STAGE_RESULT_PATH\"\n"
                "  exit 0\n"
                "fi\n"
                'test -s "$ORCH_PROMPT_PATH"\n'
                f'printf \'{step_json}\' "$ORCH_STEP_ID" > "$ORCH_STAGE_RESULT_PATH"\n',
                encoding="utf-8",
            )
            stage_script.chmod(0o755)

            worker_home = tmp_path / "node-c-home"
            worker_home.mkdir()
            proc = subprocess.run(
                [
                    str(orch_bin),
                    "--json",
                    "worker",
                    "run",
                    "--once",
                    "--server",
                    base_url,
                    "--token",
                    w_doc["token_secret"],
                    "--workspace-id",
                    str(ws_id),
                    "--worker-id",
                    str(w_doc["worker_id"]),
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
            assert proc.returncode == 0, proc.stdout + proc.stderr
            out = json.loads(proc.stdout)
            assert out["ok"] is True
            assert out["result"]["summary"]["assignments_completed"] == 1
            assert out["result"]["local_sqlite_journal"] is False

            with app.uow_factory(
                RequestMeta("verify", Surface.TEST, None, clock.now()), readonly=True
            ) as uow:
                final_task = uow.repo(RunTaskRepository).get(tasks[0].id)
                assert final_task.status is TaskStatus.ACCEPTED
                assert final_task.output_digest is not None
                assert final_task.output_digest.startswith("sha256:")
                assert final_task.current_attempt_id is not None
                final_attempt = uow.repo(AttemptRepository).get(final_task.current_attempt_id)
                assert final_attempt.state is AttemptState.SUCCEEDED
                assert uow.repo(RunRepository).get(run.id).status is RunStatus.RUNNING
                assert schedule_ready_tasks(uow, run_id=run.id, now=clock.now()) == ()

            # M5: Client B reconnects with its saved Last-Event-ID cursor and catches up missed events from C
            st_b_after, raw_b_after = _http_req(
                f"{api_url}/events?workspace_id={ws_id}&snapshot=true",
                headers={
                    "Authorization": f"Bearer {owner_token}",
                    "Last-Event-ID": str(b_saved_cursor),
                },
            )
            assert st_b_after == 200
            missed_events = _parse_sse_events(raw_b_after)
            assert missed_events, (
                "Client B must receive missed events emitted while offline during C execution"
            )
            assert all(ev["id"] > b_saved_cursor for ev in missed_events)
            missed_blob = json.dumps(missed_events)
            assert str(run.id) in missed_blob or str(tasks[0].id) in missed_blob
    finally:
        app.close()
