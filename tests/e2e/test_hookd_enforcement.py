"""End-to-end native ``orch hook`` / ``orch hookd`` and ``planner`` project hook enforcement (FC-08)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override

import pytest

from planner.bootstrap import App, build_app, build_memory_app
from planner.entrypoints.api import create_app
from planner.kernel.actor import PrincipalKind
from planner.kernel.ids import (
    EntityId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject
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
from planner.modules.execution.domain.models import (
    Run,
    RunKind,
    RunStatus,
    RunTask,
    TaskKind,
    TaskStatus,
)
from planner.modules.execution.ports import RunRepository, RunTaskRepository
from planner.modules.execution.public import ReviewVerdict, record_review_verdict
from planner.modules.planning.domain.canonical import normalize_document, specification_digest
from planner.modules.planning.domain.plan import Plan, PlanLifecycle, PlanPurpose, record_publication
from planner.modules.planning.domain.revision import RevisionOrigin, new_revision_meta
from planner.modules.planning.domain.specification import SPECIFICATION_URN, from_document
from planner.modules.planning.ports import PlanRepository, RevisionRecord, RevisionRepository
from planner.modules.workspace.domain.project import Project, ProjectState
from planner.modules.workspace.domain.slug import Slug
from planner.modules.workspace.domain.workspace import Workspace, WorkspaceState
from planner.modules.workspace.ports import ProjectRepository, WorkspaceRepository

pytestmark = [pytest.mark.e2e]

_PEPPER = b"test-e2e-hookd-pepper-32bytes!!!"


class _FixedClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 901) -> None:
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


def _make_claude_version_shim(bin_dir: Path, version: str = "2.1.316") -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "claude"
    shim.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n", encoding="utf-8")
    shim.chmod(0o755)
    return shim


@contextmanager
def _running_hookd(
    orch_bin: Path,
    *,
    runtime_dir: Path,
    checkout_root: Path,
    project_id: str,
    env: dict[str, str],
) -> Generator[Path]:
    runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            str(orch_bin),
            "hookd",
            "--checkout-root",
            str(checkout_root),
            "--project",
            project_id,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    sock_path = runtime_dir / "orch" / "hookd.sock"
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if sock_path.exists():
                break
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2.0)
                raise AssertionError(f"orch hookd exited early ({proc.returncode}): {out} {err}")
            time.sleep(0.05)
        assert sock_path.exists(), f"hookd socket did not appear at {sock_path}"
        yield sock_path
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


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
        yield f"http://127.0.0.1:{port}/api/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _http_post_json(url: str, token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}
        finally:
            exc.close()


def test_live_orch_hookd_enforces_git_and_safe_dirs_and_fails_closed(tmp_path: Path) -> None:
    """Verify native ``orch hookd`` + ``orch hook`` enforcement (D-05, zero skm-hook aliases)."""
    orch_bin = _discover_orch_binary()
    runtime_dir = tmp_path / "run"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shim_bin = _make_claude_version_shim(tmp_path / "bin", "2.1.316")
    project_id = "01900000-0000-7000-8000-000000000111"

    env = {
        "HOME": str(tmp_path),
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "PATH": f"{shim_bin.parent}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    # 1. Systemd user socket unit uses native orch-hookd (D-05, zero skm-hookd aliases)
    unit_proc = subprocess.run(
        [str(orch_bin), "hookd", "systemd-unit"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert unit_proc.returncode == 0, unit_proc.stderr
    assert "hookd.sock" in unit_proc.stdout
    assert "skm-hookd" not in unit_proc.stdout

    # 2. Live orch hookd private Unix socket enforces git_guardrails & safe_dirs
    with _running_hookd(
        orch_bin,
        runtime_dir=runtime_dir,
        checkout_root=checkout,
        project_id=project_id,
        env=env,
    ) as sock_path:
        sock_mode = stat.S_IMODE(sock_path.stat().st_mode)
        assert (sock_mode & 0o077) == 0, f"hookd socket must be private 0600, got {oct(sock_mode)}"

        status_proc = subprocess.run(
            [str(orch_bin), "--json", "hookd", "status"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert status_proc.returncode == 0, status_proc.stderr
        assert json.loads(status_proc.stdout)["result"]["socket_present"] is True

        # Dangerous git command denied on claude_code and codex
        deny_payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git reset --hard"}, "cwd": str(checkout)}
        )
        deny_claude = subprocess.run(
            [
                str(orch_bin),
                "hook",
                "PreToolUse",
                "--target",
                "claude_code",
                "--surface",
                "git_guardrails",
                "--project",
                project_id,
                "--checkout-root",
                str(checkout),
            ],
            input=deny_payload,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        assert deny_claude.returncode == 0, deny_claude.stderr
        claude_out = json.loads(deny_claude.stdout)
        assert claude_out["hookSpecificOutput"]["permissionDecision"] == "deny"

        deny_codex = subprocess.run(
            [
                str(orch_bin),
                "hook",
                "PreToolUse",
                "--target",
                "codex",
                "--surface",
                "git_guardrails",
                "--project",
                project_id,
                "--checkout-root",
                str(checkout),
            ],
            input=deny_payload,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        assert deny_codex.returncode == 2, deny_codex.stdout + deny_codex.stderr

        # Safe git status allowed
        allow_payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(checkout)}
        )
        allow_claude = subprocess.run(
            [
                str(orch_bin),
                "hook",
                "PreToolUse",
                "--target",
                "claude_code",
                "--surface",
                "git_guardrails",
                "--project",
                project_id,
                "--checkout-root",
                str(checkout),
            ],
            input=allow_payload,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        assert allow_claude.returncode == 0, allow_claude.stderr
        if allow_claude.stdout.strip():
            assert json.loads(allow_claude.stdout)["hookSpecificOutput"]["permissionDecision"] != "deny"

        # Sensitive .env access denied via safe_dirs
        env_write_payload = json.dumps(
            {"tool_name": "Write", "tool_input": {"file_path": str(checkout / ".env")}, "cwd": str(checkout)}
        )
        deny_env = subprocess.run(
            [
                str(orch_bin),
                "hook",
                "PreToolUse",
                "--target",
                "claude_code",
                "--surface",
                "safe_dirs",
                "--project",
                project_id,
                "--checkout-root",
                str(checkout),
            ],
            input=env_write_payload,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        assert deny_env.returncode == 0, deny_env.stderr
        assert json.loads(deny_env.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

        # Oversize payload fails closed (never silent allow)
        oversize = '{"tool_name":"Bash","tool_input":{"command":"' + ("x" * 700_000) + '"}}'
        over_proc = subprocess.run(
            [
                str(orch_bin),
                "hook",
                "PreToolUse",
                "--target",
                "codex",
                "--surface",
                "git_guardrails",
                "--project",
                project_id,
                "--checkout-root",
                str(checkout),
            ],
            input=oversize,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        assert over_proc.returncode == 2, over_proc.stdout + over_proc.stderr

    # 3. After hookd stops, blocking enforcement fails closed on unsupported Claude version
    old_bin = _make_claude_version_shim(tmp_path / "old-bin", "2.0.1")
    old_env = {**env, "PATH": f"{old_bin.parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    old_proc = subprocess.run(
        [
            str(orch_bin),
            "hook",
            "PreToolUse",
            "--target",
            "claude_code",
            "--surface",
            "git_guardrails",
            "--project",
            project_id,
            "--checkout-root",
            str(checkout),
        ],
        input=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(checkout)}
        ),
        env=old_env,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert old_proc.returncode == 2
    assert "HOOK_BLOCKING_UNAVAILABLE" in old_proc.stderr


def _active_pepper(app: App) -> bytes:
    """Return the active pepper from ``app``'s ``TokenPepperSource``, falling back to ``_PEPPER``."""
    if app.gateways.has(TokenPepperSource):
        return app.gateways.get(TokenPepperSource).pepper()
    return _PEPPER


def _open_e2e_app(clock: _FixedClock, entropy: _StaticEntropy) -> App:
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


def _seed_hooks_plan(
    uow: Any,
    *,
    is_pg: bool,
    plan_id: PlanId,
    revision_id: RevisionId,
    phase_id: EntityId,
    item_id: EntityId,
    ws_id: WorkspaceId,
    proj_id: ProjectId,
    owner_id: PrincipalId,
    now: datetime,
) -> None:
    plan = Plan(
        id=plan_id,
        workspace_id=ws_id,
        project_id=proj_id,
        alias="HK1",
        purpose=PlanPurpose.STANDARD,
        title="Hooks Plan",
        lifecycle=PlanLifecycle.ACTIVE,
        current_revision_id=None if is_pg else revision_id,
        next_revision_no=1 if is_pg else 2,
        row_version=1 if is_pg else 2,
        created_by=owner_id,
        created_at=now,
        updated_at=now,
        archived_at=None,
    )
    plan_repo = uow.repo(PlanRepository)
    plan_repo.add(plan)
    if not is_pg:
        return
    raw_doc: JsonObject = {
        "schema": SPECIFICATION_URN,
        "title": "Hooks Plan",
        "goal": "Project hooks E2E",
        "phases": [
            {
                "id": str(phase_id),
                "key": "P1",
                "title": "Phase 1",
                "goal": "Hooks phase",
                "design_state": "detailed",
            }
        ],
        "items": [
            {
                "id": str(item_id),
                "key": "P1.1",
                "phase": "P1",
                "title": "Hook item",
                "summary": "Hook item",
                "why": "E2E test",
                "work_kind": "code",
                "deliverables": ["Hook check"],
                "review": {
                    "mode": "required",
                    "profile": "reviewer",
                    "independence": "separate_session",
                },
            }
        ],
    }
    norm_doc = normalize_document(raw_doc)
    spec, _findings = from_document(norm_doc)
    rev_meta = new_revision_meta(
        revision_id,
        plan,
        content_digest=specification_digest(norm_doc),
        origin=RevisionOrigin.DRAFT,
        restored_from=None,
        change_reason="seed hooks plan",
        actor=owner_id,
        now=now,
    )
    uow.repo(RevisionRepository).add(
        RevisionRecord(
            meta=rev_meta,
            spec=spec,
            document=norm_doc,
            new_identities=(),
            pins=(),
            plan_relation_targets=(),
        )
    )
    plan_repo.save(record_publication(plan, revision_id, "Hooks Plan", now), expected_version=1)


def test_planner_http_project_hooks_plan_guard_review_gate_and_session_context() -> None:
    """Verify planner HTTP project hooks enforce plan_guard, review_gate, and session_context."""
    clock = _FixedClock(datetime(2026, 12, 16, 3, 0, 0, tzinfo=UTC))
    entropy = _StaticEntropy(905)
    app = _open_e2e_app(clock=clock, entropy=entropy)
    try:
        now = app.clock.now()
        owner_id = PrincipalId(app.ids.new_id())
        tag = owner_id.hex[-8:]
        ws_id = WorkspaceId(app.ids.new_id())
        proj_id = ProjectId(app.ids.new_id())
        plan_id = PlanId(app.ids.new_id())
        revision_id = RevisionId(app.ids.new_id())
        phase_id = EntityId(app.ids.new_id())
        item_id = EntityId(app.ids.new_id())
        run_id = RunId(app.ids.new_id())
        task_id = TaskId(app.ids.new_id())
        secret = generate_secret(os.urandom)
        owner_token = str(secret)
        tree_digest = "sha256:" + "d" * 64

        meta = RequestMeta("seed-hooks", Surface.TEST, None, now)
        with app.uow_factory(meta, readonly=False) as uow:
            scopes = uow.repo(ScopeRegistry)
            scopes.create(
                ScopeId(ws_id), ScopeKind.WORKSPACE, parent=ScopeId(app.instance_id), workspace_id=ws_id
            )
            scopes.create(ScopeId(proj_id), ScopeKind.PROJECT, parent=ScopeId(ws_id), workspace_id=ws_id)
            scopes.create(ScopeId(plan_id), ScopeKind.PLAN, parent=ScopeId(proj_id), workspace_id=ws_id)
            scopes.create(ScopeId(run_id), ScopeKind.RUN, parent=ScopeId(plan_id), workspace_id=ws_id)
            uow.repo(WorkspaceRepository).add(
                Workspace(
                    id=ws_id,
                    slug=Slug(f"hooks-ws-{tag}"),
                    title="Hooks Workspace",
                    state=WorkspaceState.ACTIVE,
                    row_version=1,
                    created_at=now,
                )
            )
            uow.repo(ProjectRepository).add(
                Project(
                    id=proj_id,
                    workspace_id=ws_id,
                    slug=Slug(f"hooks-proj-{tag}"),
                    title="Hooks Project",
                    description="Project hooks E2E",
                    state=ProjectState.ACTIVE,
                    row_version=1,
                    created_at=now,
                )
            )
            uow.repo(PrincipalRepository).add(
                Principal(
                    id=owner_id,
                    kind=PrincipalKind.HUMAN,
                    display_name="Hooks Owner",
                    state=PrincipalState.ACTIVE,
                    row_version=1,
                    created_at=now,
                    created_by=None,
                )
            )
            uow.repo(MembershipRepository).upsert(
                Membership(
                    scope_id=ScopeId(ws_id),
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
                    kind=TokenKind.PERSONAL,
                    name="hooks-pat",
                    prefix=secret.prefix,
                    secret_hash=hash_secret(secret, _active_pepper(app)),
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
            _seed_hooks_plan(
                uow,
                is_pg=app.backend is None,
                plan_id=plan_id,
                revision_id=revision_id,
                phase_id=phase_id,
                item_id=item_id,
                ws_id=ws_id,
                proj_id=proj_id,
                owner_id=owner_id,
                now=now,
            )
            uow.repo(RunRepository).add(
                Run(
                    id=run_id,
                    workspace_id=ws_id,
                    project_id=proj_id,
                    scope_id=ScopeId(run_id),
                    kind=RunKind.PLAN,
                    status=RunStatus.RUNNING,
                    plan_id=plan_id,
                    revision_id=revision_id,
                    spec_id="hooks-spec",
                    spec_digest="sha256:" + "a" * 64,
                    created_by=owner_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            uow.repo(RunTaskRepository).add_many(
                (
                    RunTask(
                        id=task_id,
                        run_id=run_id,
                        workspace_id=ws_id,
                        plan_id=plan_id,
                        revision_id=revision_id,
                        spec_entity_id=item_id,
                        spec_entity_kind="item",
                        display_key="P1.1",
                        position=0,
                        kind=TaskKind.ITEM,
                        status=TaskStatus.EXECUTING,
                        work_kind="code",
                        profile="executor",
                        review_mode="required",
                        review_profile="reviewer",
                        declared_write_scope=({"mount": "main", "pattern": "src/critical/**"},),
                        checks=(),
                        task_digest="sha256:" + "b" * 64,
                        last_activity_at=now,
                    ),
                ),
                (),
            )
            uow.commit()

        with _live_server(app) as api_url:
            eval_url = f"{api_url}/projects/{proj_id}/hooks/evaluate"

            # 1. plan_guard blocks edits overlapping active planned task write_scope
            st, body = _http_post_json(
                eval_url,
                owner_token,
                {
                    "schema_version": "v1",
                    "project_id": str(proj_id),
                    "target": "claude_code",
                    "surface": "lifecycle.plan_guard",
                    "mode": "strict",
                    "event": {"cwd": "/repo", "paths": ["/repo/src/critical/auth.py"]},
                },
            )
            assert st == 200
            assert body["decision"]["verdict"] == "deny"

            # 2. review_gate denies when no fresh green review exists for current_tree_digest
            st, body = _http_post_json(
                eval_url,
                owner_token,
                {
                    "schema_version": "v1",
                    "project_id": str(proj_id),
                    "target": "claude_code",
                    "surface": "lifecycle.review_gate",
                    "mode": "strict",
                    "current_tree_digest": tree_digest,
                    "event": {"cwd": "/repo"},
                },
            )
            assert st == 200
            assert body["decision"]["verdict"] == "deny"

            # Record fresh green review matching tree_digest -> review_gate allows
            with app.uow_factory(RequestMeta("add-review", Surface.TEST, None, now), readonly=False) as uow:
                record_review_verdict(
                    uow,
                    run_id=run_id,
                    task_id=task_id,
                    profile="reviewer",
                    verdict=ReviewVerdict.GREEN,
                    tree_digest=tree_digest,
                    open_blockers=0,
                    summary="All checks passed",
                    ids=app.ids,
                    now=now,
                )
                uow.commit()

            st, body = _http_post_json(
                eval_url,
                owner_token,
                {
                    "schema_version": "v1",
                    "project_id": str(proj_id),
                    "target": "claude_code",
                    "surface": "lifecycle.review_gate",
                    "mode": "strict",
                    "current_tree_digest": tree_digest,
                    "event": {"cwd": "/repo"},
                },
            )
            assert st == 200
            assert body["decision"]["verdict"] == "allow"

            # 3. session_context returns bounded, secret-free context
            st, body = _http_post_json(
                eval_url,
                owner_token,
                {
                    "schema_version": "v1",
                    "project_id": str(proj_id),
                    "target": "claude_code",
                    "surface": "context.session_start",
                    "mode": "strict",
                    "event": {"cwd": "/repo"},
                },
            )
            assert st == 200
            ctx_text = body["policy_context"]["session_context"]
            assert isinstance(ctx_text, str)
            assert len(ctx_text) <= 4096
            assert owner_token not in ctx_text
    finally:
        app.close()
