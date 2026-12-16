"""Real PostgreSQL planner API + worker launcher for Playwright E2E (``make e2e-web``)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import dataclasses
import errno
import hashlib
import json
import os
import secrets
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src"
for _path in (str(_SRC_ROOT), str(_REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import psycopg  # noqa: E402
import uvicorn  # noqa: E402
from psycopg import conninfo, sql  # noqa: E402
from tools.verify_pg_migrations import apply_and_verify_migrations, resolve_dsn  # noqa: E402

from planner.bootstrap.composition import App, build_app  # noqa: E402
from planner.bootstrap.schema_loader import _walk_settings_leaves  # noqa: E402
from planner.entrypoints.api import create_app  # noqa: E402
from planner.kernel.actor import Actor  # noqa: E402
from planner.kernel.ids import PrincipalId, ScopeId  # noqa: E402
from planner.kernel.ports_uow import RequestMeta, Surface  # noqa: E402
from planner.modules.access.domain.membership import Membership, Role  # noqa: E402
from planner.modules.access.domain.principal import Principal, PrincipalKind, PrincipalState  # noqa: E402
from planner.modules.access.domain.token import (  # noqa: E402
    ApiToken,
    TokenId,
    TokenKind,
    generate_secret,
    hash_secret,
)
from planner.modules.access.ports import (  # noqa: E402
    MembershipRepository,
    PrincipalRepository,
    TokenRepository,
)
from planner.modules.settings.generated.commands import SetValue, SetValueDefsScopeRef  # noqa: E402
from planner.modules.workspace.generated.commands import (  # noqa: E402
    AttachRepository,
    BindCheckout,
    CreateProject,
    CreateWorkspace,
    RegisterHost,
    RegisterHostDefsHostPlatform,
    RegisterRepository,
    RegisterWorker,
)
from planner.modules.workspace.generated.commands import (  # noqa: E402
    HostArch as CmdHostArch,
)
from planner.modules.workspace.generated.commands import (  # noqa: E402
    HostOs as CmdHostOs,
)
from planner.modules.workspace.generated.documents import (  # noqa: E402
    HostArch,
    HostOs,
    WorkerCapabilities,
    WorkerCapabilitiesDefsHostPlatform,
)
from planner.platform.config.bootstrap import WebAuthConfig  # noqa: E402
from planner.platform.config.registry import (  # noqa: E402
    SectionInfo,
    SettingsRegistry,
    schema_closure_digest,
)
from planner.platform.schema.registry import SchemaRegistry  # noqa: E402

__all__ = ["main"]

_TEST_DB_ENV = "PLANNER_TEST_DATABASE_URL"
_GIT_BIN = shutil.which("git") or "/usr/bin/git"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        return int(sock.getsockname()[1])


def _create_disposable_database(base_dsn: str) -> tuple[str, str]:
    """Create a fresh disposable ``planner_e2e_<hex>`` database from a validated test DSN."""
    safe_base_dsn = resolve_dsn(base_dsn)
    params = conninfo.conninfo_to_dict(safe_base_dsn)
    disposable_db = f"planner_e2e_{secrets.token_hex(8)}"
    disposable_dsn = conninfo.make_conninfo(**{**params, "dbname": disposable_db})
    with psycopg.connect(safe_base_dsn, autocommit=True, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(disposable_db)))
    return disposable_db, disposable_dsn


def _drop_disposable_database(base_dsn: str, disposable_db: str) -> None:
    """Force-drop the disposable E2E database created for this launcher run."""
    with psycopg.connect(base_dsn, autocommit=True, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(disposable_db)))


def _run_git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        [_GIT_BIN, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _init_git_repo(repo_dir: Path) -> tuple[str, str]:
    src_dir = repo_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    app_file = src_dir / "app.py"
    app_file.write_text("def synthetic_answer() -> int:\n    return 0\n", encoding="utf-8")
    _run_git(repo_dir, "init", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Planner E2E")
    _run_git(repo_dir, "config", "user.email", "planner-e2e@example.invalid")
    _run_git(repo_dir, "add", "src/app.py")
    _run_git(repo_dir, "commit", "-m", "Initial synthetic stub")
    head = _run_git(repo_dir, "rev-parse", "HEAD")
    tree = _run_git(repo_dir, "rev-parse", "HEAD^{tree}")
    return head, tree


def _seed_instance(
    app: App,
    *,
    pepper_bytes: bytes,
    repo_dir: Path,
    base_commit: str,
) -> dict[str, str]:
    now = app.clock.now()
    owner_id = PrincipalId(app.ids.new_id())
    token_id = TokenId(app.ids.new_id())
    token_secret = generate_secret(os.urandom)
    token_hash = hash_secret(token_secret, pepper_bytes)

    meta = RequestMeta("e2e-seed", Surface.CLI, None, now, client="e2e-launcher")
    with app.uow_factory(meta, readonly=False) as uow:
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="E2E Owner",
                state=PrincipalState.ACTIVE,
                created_at=now,
                created_by=owner_id,
                row_version=1,
            )
        )
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=ScopeId(app.instance_id),
                principal_id=owner_id,
                role=Role.OWNER,
                granted_by=None,
                granted_at=now,
            )
        )
        uow.repo(TokenRepository).add(
            ApiToken(
                id=token_id,
                principal_id=owner_id,
                kind=TokenKind.PERSONAL,
                name="e2e-owner-token",
                prefix=token_secret.prefix,
                secret_hash=token_hash,
                scope_id=ScopeId(app.instance_id),
                permissions=None,
                expires_at=None,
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

    owner_actor = Actor(
        principal_id=owner_id,
        kind=PrincipalKind.HUMAN,
        display_name="E2E Owner",
    )
    client = app.client(actor=owner_actor, surface=Surface.CLI)

    ws_res = cast("Any", client.dispatch(CreateWorkspace(slug="e2e-workspace", title="E2E Workspace")))
    proj_res = cast(
        "Any",
        client.dispatch(
            CreateProject(
                workspace_id=ws_res.workspace_id,
                slug="m5-acceptance",
                title="M5 acceptance",
                description="Playwright acceptance workspace project",
            )
        ),
    )
    host_res = cast(
        "Any",
        client.dispatch(
            RegisterHost(
                name="e2e-host",
                platform=RegisterHostDefsHostPlatform(os=CmdHostOs.LINUX, arch=CmdHostArch.X86_64),
            )
        ),
    )
    worker_res = cast(
        "Any",
        client.dispatch(
            RegisterWorker(
                workspace_id=ws_res.workspace_id,
                host_id=host_res.host_id,
                display_name="e2e-worker",
                capabilities=WorkerCapabilities(
                    runtimes=("fake",),
                    isolation_profiles=("worktree",),
                    max_concurrency=2,
                    labels=("e2e",),
                    platform=WorkerCapabilitiesDefsHostPlatform(os=HostOs.LINUX, arch=HostArch.X86_64),
                    planner_version="0.1.0",
                ),
            )
        ),
    )
    repo_res = cast(
        "Any",
        client.dispatch(
            RegisterRepository(
                workspace_id=ws_res.workspace_id,
                title="Main Repo",
                remote_url=None,
                external_id=None,
            )
        ),
    )
    client.dispatch(
        AttachRepository(
            project_id=proj_res.project_id,
            repository_id=repo_res.repository_id,
            mount_name="main",
            role="primary",
        )
    )
    client.dispatch(
        BindCheckout(
            repository_id=repo_res.repository_id,
            host_id=host_res.host_id,
            local_locator=str(repo_dir),
            observed_toplevel=str(repo_dir),
            observed_remotes=(),
            observed_head=base_commit,
            observed_dirty=False,
            observed_at=now,
            project_id=proj_res.project_id,
        )
    )
    client.dispatch(
        SetValue(
            scope=SetValueDefsScopeRef(level="instance"),
            key="execution.review.max_rounds",
            value=5,
            reason="E2E review round ceiling",
        )
    )
    return {
        "token": str(token_secret),
        "workspaceId": str(ws_res.workspace_id),
        "projectId": str(proj_res.project_id),
        "hostId": str(host_res.host_id),
        "workerId": str(worker_res.worker_id),
        "workerToken": str(worker_res.token_secret),
        "repositoryId": str(repo_res.repository_id),
    }


def _wait_for_server(base_url: str, *, timeout_seconds: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    url = f"{base_url}/health/live"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.1)
    raise RuntimeError(f"Planner ASGI server did not become live at {url} within {timeout_seconds}s")


# --- Worker sandbox & HTTP execution loop (--worker subprocess) ---


def _install_no_network_seccomp() -> None:
    """Block INET/INET6 socket creation in kernel for the check command & all child subprocesses."""
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    insns = (
        struct.pack("HBBI", 0x20, 0, 0, 0),  # ld nr (offset 0)
        struct.pack("HBBI", 0x15, 1, 0, 41),  # jeq SYS_socket (41)
        struct.pack("HBBI", 0x15, 0, 4, 53),  # jeq SYS_socketpair (53) -> ALLOW if neither
        struct.pack("HBBI", 0x20, 0, 0, 16),  # ld args[0] domain
        struct.pack("HBBI", 0x15, 1, 0, 2),  # jeq AF_INET (2)
        struct.pack("HBBI", 0x15, 0, 1, 10),  # jeq AF_INET6 (10)
        struct.pack("HBBI", 0x06, 0, 0, 0x00050000 | errno.EPERM),  # RET EPERM
        struct.pack("HBBI", 0x06, 0, 0, 0x7FFF0000),  # RET ALLOW
    )
    raw = b"".join(insns)
    buf = ctypes.create_string_buffer(raw)

    class _SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    prog = _SockFprog(len(insns), ctypes.addressof(buf))
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
    if libc.prctl(22, 2, ctypes.byref(prog)) != 0:  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
        raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP failed")


class _WorkerHttpClient:
    def __init__(self, base_url: str, token: str) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._seq = 0

    @property
    def token(self) -> str:
        return self._token

    def next_key(self) -> str:
        self._seq += 1
        return f"e2e_worker_{os.getpid()}_{self._seq}"

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Planner-Client-Version": "0.1.0",
        }
        if idempotent:
            headers["Idempotency-Key"] = self.next_key()
        if extra_headers:
            headers.update(extra_headers)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self._base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                raw = resp.read().decode("utf-8")
                return cast("dict[str, Any]", json.loads(raw)) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: {err_body}") from exc


def _resolve_command_argv(defn: Mapping[str, Any]) -> list[str]:
    argv_raw = defn.get("argv")
    if isinstance(argv_raw, Sequence) and not isinstance(argv_raw, (str, bytes)) and argv_raw:
        return [str(x) for x in argv_raw]
    cmd_str = defn.get("command")
    if isinstance(cmd_str, str) and cmd_str.strip():
        return shlex.split(cmd_str)
    raise ValueError(f"Check definition has no argv/command: {defn!r}")


def _minimal_command_env(cwd: Path) -> dict[str, str]:
    """Return a minimal environment stripped of launcher secrets and database URLs."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(cwd),
        "TMPDIR": tempfile.gettempdir(),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


def _run_sandboxed_command(argv: list[str], cwd: Path, timeout_seconds: int = 30) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=_minimal_command_env(cwd),
            check=False,
            preexec_fn=_install_no_network_seccomp,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        ok = proc.returncode == 0
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return ok, output[:2000]
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def _seal_repo_output(
    client: _WorkerHttpClient,
    *,
    assignment_id: str,
    fencing_token: int,
    stage_record_id: str,
    repo_dir: Path,
    repository_id: str,
    base_commit: str,
) -> tuple[str, str]:
    head_commit = _run_git(repo_dir, "rev-parse", "HEAD")
    tree_sha = _run_git(repo_dir, "rev-parse", "HEAD^{tree}")
    changed_paths: list[dict[str, Any]] = []
    app_file = repo_dir / "src" / "app.py"
    if app_file.exists():
        blob_oid = _run_git(repo_dir, "hash-object", "src/app.py")
        path_b64 = base64.urlsafe_b64encode(b"src/app.py").decode("ascii").rstrip("=")
        changed_paths.append(
            {
                "mount": "main",
                "path_bytes": path_b64,
                "fingerprint": f"100644 {blob_oid}",
            }
        )
    res = client.request(
        "POST",
        f"/api/v1/worker/assignments/{assignment_id}/outputs",
        body={
            "fencing_token": fencing_token,
            "stage_record_id": stage_record_id,
            "source": "executor",
            "manifest": {
                "algorithm": "skm-output-v2",
                "mounts": [
                    {
                        "mount": "main",
                        "repository_id": repository_id,
                        "object_format": "sha1",
                        "base_commit": base_commit,
                        "head_commit": head_commit,
                        "tree_sha": tree_sha,
                    }
                ],
                "changed_paths": changed_paths,
            },
        },
        idempotent=True,
    )
    return str(res["output_id"]), str(res["manifest_digest"])


def _call_stage_mcp(
    client: _WorkerHttpClient,
    *,
    assignment_id: str,
    fencing_token: int,
    attempt_id: str,
    worker_id: str,
    stage_record_id: str,
    tool_name: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    res = client.request(
        "POST",
        f"/api/v1/worker/assignments/{assignment_id}/mcp",
        body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": dict(arguments)},
        },
        extra_headers={
            "X-Orch-Fencing-Token": str(fencing_token),
            "X-Orch-Attempt-Id": attempt_id,
            "X-Orch-Worker-Id": worker_id,
            "X-Orch-Stage-Record-Id": stage_record_id,
        },
    )
    if "error" in res or cast("Mapping[str, Any]", res.get("result") or {}).get("isError"):
        raise RuntimeError(f"MCP {tool_name} failed: {json.dumps(res, ensure_ascii=False)}")
    return res


def _execute_agent_step(
    client: _WorkerHttpClient,
    *,
    claim: Mapping[str, Any],
    stage_id: str,
    stage_record_id: str,
    repo_dir: Path,
    repository_id: str,
    base_commit: str,
    worker_id: str,
) -> Mapping[str, Any]:
    assignment_id = str(claim["assignment_id"])
    attempt_id = str(claim["attempt_id"])
    run_id = str(claim["run_id"])
    task_id = str(claim["task_id"])
    fencing_token = int(claim["fencing_token"])
    attempt_count = int(cast("Mapping[str, Any]", claim.get("task", {})).get("attempt_count", 1))

    inbox_url = f"/api/v1/inbox?scope=run:{run_id}&kinds=question&states=open,answered"
    inbox = client.request("GET", inbox_url)
    q_items = cast("list[Mapping[str, Any]]", inbox.get("items", []))
    answered = [it for it in q_items if it.get("state") == "answered" and it.get("task_id") == task_id]

    if attempt_count == 1 and not answered:
        _call_stage_mcp(
            client,
            assignment_id=assignment_id,
            fencing_token=fencing_token,
            attempt_id=attempt_id,
            worker_id=worker_id,
            stage_record_id=stage_record_id,
            tool_name="planner_record_note",
            arguments={"note": "First synthetic implementation"},
        )
        time.sleep(1.5)
        output_id, output_digest = _seal_repo_output(
            client,
            assignment_id=assignment_id,
            fencing_token=fencing_token,
            stage_record_id=stage_record_id,
            repo_dir=repo_dir,
            repository_id=repository_id,
            base_commit=base_commit,
        )
        res = client.request(
            "POST",
            f"/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
            body={
                "fencing_token": fencing_token,
                "stage_id": stage_id,
                "state": "succeeded",
                "outcome_kind": "success",
                "output_id": output_id,
                "output_digest": output_digest,
                "result_payload": {},
            },
            idempotent=True,
        )
        return cast("Mapping[str, Any]", res.get("next", {"kind": "release"}))

    if not answered:
        _call_stage_mcp(
            client,
            assignment_id=assignment_id,
            fencing_token=fencing_token,
            attempt_id=attempt_id,
            worker_id=worker_id,
            stage_record_id=stage_record_id,
            tool_name="planner_ask_question",
            arguments={
                "run_id": run_id,
                "task_id": task_id,
                "prompt": "Which synthetic behavior should be implemented?",
                "options": [],
            },
        )
        res = client.request(
            "POST",
            f"/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
            body={
                "fencing_token": fencing_token,
                "stage_id": stage_id,
                "state": "failed",
                "outcome_kind": "runtime_error",
                "error_code": "WAITING_ANSWER",
                "result_payload": {"awaiting_answer": True},
            },
            idempotent=True,
        )
        return cast("Mapping[str, Any]", res.get("next", {"kind": "release"}))

    app_file = repo_dir / "src" / "app.py"
    app_file.write_text("def synthetic_answer() -> int:\n    return 42\n", encoding="utf-8")
    _run_git(repo_dir, "add", "src/app.py")
    if _run_git(repo_dir, "status", "--porcelain"):
        _run_git(repo_dir, "commit", "-m", "Implement synthetic return 42")
    output_id, output_digest = _seal_repo_output(
        client,
        assignment_id=assignment_id,
        fencing_token=fencing_token,
        stage_record_id=stage_record_id,
        repo_dir=repo_dir,
        repository_id=repository_id,
        base_commit=base_commit,
    )
    res = client.request(
        "POST",
        f"/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
        body={
            "fencing_token": fencing_token,
            "stage_id": stage_id,
            "state": "succeeded",
            "outcome_kind": "success",
            "output_id": output_id,
            "output_digest": output_digest,
            "result_payload": {},
        },
        idempotent=True,
    )
    return cast("Mapping[str, Any]", res.get("next", {"kind": "release"}))


def _execute_checks_step(
    client: _WorkerHttpClient,
    *,
    assignment_id: str,
    fencing_token: int,
    stage_id: str,
    begun: Mapping[str, Any],
    repo_dir: Path,
) -> Mapping[str, Any]:
    stage_record_id = str(begun["stage_record_id"])
    specs = cast("list[Mapping[str, Any]]", begun.get("checks", []))
    check_results: list[dict[str, Any]] = []
    any_failed = False
    any_manual = False
    for chk in specs:
        ck = str(chk["check_key"])
        kind = str(chk.get("kind", "command"))
        defn = cast("Mapping[str, Any]", chk.get("definition") or {})
        if kind == "manual":
            any_manual = True
            check_results.append(
                {
                    "check_key": ck,
                    "outcome": "manual_pending",
                    "actor_role": str(defn.get("actor_role") or "owner"),
                    "instructions": str(defn.get("instructions_md") or ""),
                }
            )
            continue
        argv = _resolve_command_argv(defn)
        timeout = int(defn.get("timeout_seconds") or 30)
        passed, out = _run_sandboxed_command(argv, cwd=repo_dir, timeout_seconds=timeout)
        print(f"[worker] check {ck} passed={passed} output={out!r}", file=sys.stderr, flush=True)
        if not passed:
            any_failed = True
        check_results.append({"check_key": ck, "outcome": "passed" if passed else "failed"})

    if any_failed:
        state, outcome_kind = "failed", "checks_failed"
        check_results = [item for item in check_results if item.get("outcome") != "manual_pending"]
    elif any_manual:
        state, outcome_kind = "succeeded", "manual_pending"
    else:
        state, outcome_kind = "succeeded", "success"

    res = client.request(
        "POST",
        f"/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
        body={
            "fencing_token": fencing_token,
            "stage_id": stage_id,
            "state": state,
            "outcome_kind": outcome_kind,
            **({"error_code": "CHECKS_FAILED"} if any_failed else {}),
            "result_payload": {"checks": check_results},
        },
        idempotent=True,
    )
    return cast("Mapping[str, Any]", res.get("next", {"kind": "release"}))


@contextlib.contextmanager
def _attempt_worktree(repo_dir: Path, *, attempt_id: str) -> Iterator[Path]:
    """Create a fresh detached git worktree for a single attempt and remove it cleanly on exit."""
    worktrees_root = repo_dir.parent / "worktrees"
    worktrees_root.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in attempt_id)[:32] or "attempt"
    attempt_dir = worktrees_root / f"{safe_id}-{secrets.token_hex(4)}"
    _run_git(repo_dir, "worktree", "add", "--detach", str(attempt_dir), "HEAD")
    try:
        yield attempt_dir
    finally:
        try:
            _run_git(repo_dir, "worktree", "remove", "--force", str(attempt_dir))
        except (OSError, subprocess.SubprocessError):
            shutil.rmtree(attempt_dir, ignore_errors=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                _run_git(repo_dir, "worktree", "prune")


def _execute_claim(
    client: _WorkerHttpClient,
    *,
    claim: Mapping[str, Any],
    repo_dir: Path,
    repository_id: str,
    base_commit: str,
    worker_id: str,
) -> None:
    assignment_id = str(claim["assignment_id"])
    attempt_id = str(claim.get("attempt_id") or assignment_id)
    fencing_token = int(claim["fencing_token"])
    instruction = cast("Mapping[str, Any]", claim["instruction"])
    print(
        f"[worker] claimed assignment={assignment_id} attempt={claim.get('attempt_id')} "
        f"task_status={cast('Mapping[str, Any]', claim.get('task') or {}).get('status')} "
        f"attempt_count={cast('Mapping[str, Any]', claim.get('task') or {}).get('attempt_count')} "
        f"instruction={instruction}",
        file=sys.stderr,
        flush=True,
    )

    with _attempt_worktree(repo_dir, attempt_id=attempt_id) as attempt_dir:
        while instruction.get("kind") == "run_stage":
            stage_id = str(instruction["stage_id"])
            round_no = int(instruction.get("round_no", 1))
            decision_id = str(instruction["decision_id"]) if instruction.get("decision_id") else None
            begun = client.request(
                "POST",
                f"/api/v1/worker/assignments/{assignment_id}/stages",
                body={
                    "fencing_token": fencing_token,
                    "stage_id": stage_id,
                    "round_no": round_no,
                    "runtime_token_secret": str(generate_secret(os.urandom)),
                    **({"decision_id": decision_id} if decision_id else {}),
                },
                idempotent=True,
            )
            if begun.get("outcome") == "already_completed":
                instruction = cast("Mapping[str, Any]", begun.get("next", {"kind": "release"}))
                continue

            stage_record_id = str(begun["stage_record_id"])
            stage_type = str(begun.get("stage_type", stage_id))

            if stage_type == "agent_step":
                instruction = _execute_agent_step(
                    client,
                    claim=claim,
                    stage_id=stage_id,
                    stage_record_id=stage_record_id,
                    repo_dir=attempt_dir,
                    repository_id=repository_id,
                    base_commit=base_commit,
                    worker_id=worker_id,
                )
                continue

            if stage_type == "run_checks":
                instruction = _execute_checks_step(
                    client,
                    assignment_id=assignment_id,
                    fencing_token=fencing_token,
                    stage_id=stage_id,
                    begun=begun,
                    repo_dir=attempt_dir,
                )
                continue

            if stage_type == "agent_review":
                outcome_kind = "verdict_green"
                result_payload: dict[str, Any] = {
                    "verdict": "green",
                    "open_blockers": 0,
                    "summary": "Synthetic review passed",
                }
            else:
                outcome_kind = "accepted" if "gate" in stage_type else "success"
                result_payload = {}
            res = client.request(
                "POST",
                f"/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
                body={
                    "fencing_token": fencing_token,
                    "stage_id": stage_id,
                    "state": "succeeded",
                    "outcome_kind": outcome_kind,
                    "result_payload": result_payload,
                },
                idempotent=True,
            )
            instruction = cast("Mapping[str, Any]", res.get("next", {"kind": "release"}))

    client.request(
        "POST",
        f"/api/v1/worker/assignments/{assignment_id}/release",
        body={
            "fencing_token": fencing_token,
            "reason": str(instruction.get("release_reason") or "done"),
        },
        idempotent=True,
    )


def _run_worker_loop(
    *,
    base_url: str,
    token: str,
    workspace_id: str,
    host_id: str,
    worker_id: str,
    repo_dir: Path,
    repository_id: str,
    base_commit: str,
) -> int:
    stop = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    client = _WorkerHttpClient(base_url, token)
    last_hb = 0.0
    print(f"[worker] started worker_id={worker_id} repo={repo_dir}", file=sys.stderr, flush=True)

    while not stop:
        now = time.monotonic()
        if now - last_hb >= 3.0:
            try:
                client.request(
                    "POST",
                    "/api/v1/worker/heartbeat",
                    body={
                        "worker_id": worker_id,
                        "capabilities": {
                            "runtimes": ["fake"],
                            "isolation_profiles": ["worktree"],
                            "max_concurrency": 2,
                            "labels": ["e2e"],
                            "platform": {"os": "linux", "arch": "x86_64"},
                            "planner_version": "0.1.0",
                        },
                    },
                )
                last_hb = now
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as exc:
                print(f"[worker] heartbeat error: {exc}", file=sys.stderr, flush=True)
        try:
            claim = client.request(
                "POST",
                "/api/v1/worker/assignments/claim",
                body={
                    "worker_id": worker_id,
                    "host_id": host_id,
                    "workspace_id": workspace_id,
                    "worker_version": "0.1.0",
                    "lease_ttl_seconds": 300,
                },
                idempotent=True,
            )
            if claim.get("assignment_id"):
                _execute_claim(
                    client,
                    claim=claim,
                    repo_dir=repo_dir,
                    repository_id=repository_id,
                    base_commit=base_commit,
                    worker_id=worker_id,
                )
                continue
        except (OSError, urllib.error.URLError, RuntimeError, ValueError) as exc:
            print(f"[worker] loop error: {exc}", file=sys.stderr, flush=True)
        time.sleep(0.25)
    return 0


def _spawn_worker_process(
    *,
    base_url: str,
    seeded: Mapping[str, str],
    repo_dir: Path,
    base_commit: str,
    worker_log: Path,
) -> tuple[subprocess.Popen[bytes], Any]:
    worker_fh = worker_log.open("a", encoding="utf-8")
    worker_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(repo_dir.parent),
        "TMPDIR": tempfile.gettempdir(),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONPATH": f"{_REPO_ROOT / 'tests'}{os.pathsep}{_SRC_ROOT}",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "support.processes",
            "--worker",
            "--base-url",
            base_url,
            "--token",
            seeded["workerToken"],
            "--workspace-id",
            seeded["workspaceId"],
            "--host-id",
            seeded["hostId"],
            "--worker-id",
            seeded["workerId"],
            "--repo-dir",
            str(repo_dir),
            "--repository-id",
            seeded["repositoryId"],
            "--base-commit",
            base_commit,
        ],
        cwd=str(_REPO_ROOT),
        env=worker_env,
        stdout=worker_fh,
        stderr=worker_fh,
    )
    return proc, worker_fh


@contextlib.contextmanager
def _shutdown_signal_handler() -> Iterator[Callable[[], None]]:
    """Install SIGTERM/SIGINT handlers and wakeup pipe before emitting readiness."""
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    stop_requested = False

    def _handle_sig(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        with contextlib.suppress(OSError):
            os.write(wake_w, b"x")

    prev_term = signal.signal(signal.SIGTERM, _handle_sig)
    prev_int = signal.signal(signal.SIGINT, _handle_sig)

    def _wait() -> None:
        stdin_fd: int | None = None
        try:
            fd = sys.stdin.fileno()
            if fd >= 0:
                stdin_fd = fd
        except (AttributeError, OSError, ValueError):
            stdin_fd = None

        while not stop_requested:
            watch_fds = [wake_r] if stdin_fd is None else [wake_r, stdin_fd]
            try:
                ready, _, _ = select.select(watch_fds, [], [])
            except InterruptedError:
                continue
            except OSError:
                break
            if wake_r in ready or stop_requested:
                break
            if stdin_fd is not None and stdin_fd in ready:
                try:
                    chunk = os.read(stdin_fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break

    try:
        yield _wait
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        with contextlib.suppress(OSError):
            os.close(wake_r)
        with contextlib.suppress(OSError):
            os.close(wake_w)


def _await_shutdown_signal() -> None:
    with _shutdown_signal_handler() as wait_for_shutdown:
        wait_for_shutdown()


def _prepare_runtime_dirs() -> tuple[Path, Path, Path, Path, Path, Path, Path]:
    temp_root = Path(tempfile.mkdtemp(prefix="planner-e2e-"))
    logs_dir, state_dir, blobs_dir = temp_root / "logs", temp_root / "state", temp_root / "blobs"
    repo_dir = temp_root / "repos" / "main"
    for folder in (logs_dir, state_dir, blobs_dir, repo_dir):
        folder.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)
    blobs_dir.chmod(0o700)
    serve_log, worker_log = logs_dir / "serve.stderr", logs_dir / "worker.stderr"
    serve_log.write_text("", encoding="utf-8")
    worker_log.write_text("", encoding="utf-8")
    return temp_root, logs_dir, state_dir, blobs_dir, repo_dir, serve_log, worker_log


class _E2EExecutionSettings:
    pass


class _E2EUiSettings:
    pass


class _E2EWorkerSettings:
    pass


def _install_e2e_settings_sections(app: App) -> App:
    """Register ``execution``, ``ui`` and ``worker`` settings sections from web fixtures when absent."""
    existing = {sec.id for sec in app.settings.sections()}
    targets = (
        ("execution", "Execution", _E2EExecutionSettings, "execution.v1.json"),
        ("ui", "UI", _E2EUiSettings, "ui.v1.json"),
        ("worker", "Worker", _E2EWorkerSettings, "worker.v1.json"),
    )
    if all(sec_id in existing for sec_id, *_ in targets):
        return app

    docs: dict[str, Any] = {urn: dict(app.schemas.get(urn)) for urn in app.schemas.urns()}
    web_schema_root = _REPO_ROOT / "web" / "src" / "schemas"
    for schema_path in sorted(web_schema_root.rglob("*.json")):
        doc = json.loads(schema_path.read_text(encoding="utf-8"))
        if isinstance(doc, Mapping) and isinstance(doc.get("$id"), str):
            docs[str(doc["$id"])] = doc

    fixture_dir = _REPO_ROOT / "web" / "tests" / "fixtures" / "schemas" / "settings"
    loaded_urns: list[str] = []
    for _sec_id, _title, _cls, filename in targets:
        fixture_path = fixture_dir / filename
        if fixture_path.is_file():
            doc = json.loads(fixture_path.read_text(encoding="utf-8"))
            urn = str(doc["$id"])
            docs[urn] = doc
            loaded_urns.append(urn)

    extended_schemas = SchemaRegistry.from_documents(docs)
    free_registry = extended_schemas.dialect_free_registry()
    reg_any = cast("Any", app.settings)
    specs = dict(reg_any._specs)
    sections = dict(reg_any._sections)
    validators = dict(reg_any._validators)
    compiled = dict(reg_any._compiled)

    for sec_id, title, view_cls, filename in targets:
        if sec_id in existing:
            continue
        fixture_path = fixture_dir / filename
        if not fixture_path.is_file():
            continue
        urn = f"urn:planner:settings:{sec_id}:v1"
        sec_keys: list[str] = []
        _walk_settings_leaves(
            extended_schemas.get(urn),
            sec_id,
            section_id=sec_id,
            owner="execution",
            free_registry=free_registry,
            specs=specs,
            compiled=compiled,
            section_keys=sec_keys,
        )
        sections[sec_id] = SectionInfo(
            id=sec_id,
            owner="execution",
            title=title,
            schema_urn=urn,
            view=view_cls,
            validators=(),
            keys=tuple(sec_keys),
        )

    closure_urns = [sec.schema_urn for sec in sections.values() if sec.schema_urn in extended_schemas.urns()]
    digest = schema_closure_digest(extended_schemas, closure_urns) if closure_urns else app.settings.digest
    extended_settings = SettingsRegistry(specs, sections, validators, compiled, digest)
    cfg_any = cast("Any", app.config)
    with cfg_any._lock:
        cfg_any._registry = extended_settings
        cfg_any._cache.clear()
    return dataclasses.replace(app, settings=extended_settings)


def _shutdown_launcher_resources(
    *,
    banner_out: Any,
    worker_proc: subprocess.Popen[bytes] | None,
    server: uvicorn.Server | None,
    server_thread: threading.Thread | None,
    app: App | None,
    serve_fh: Any,
    worker_fh: Any,
    temp_root: Path | None,
    base_dsn: str,
    disposable_db: str,
) -> None:
    if banner_out is not None:
        with contextlib.suppress(OSError):
            banner_out.close()
    if worker_proc is not None and worker_proc.poll() is None:
        worker_proc.terminate()
        try:
            worker_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            worker_proc.kill()
    if server is not None:
        server.should_exit = True
    if server_thread is not None:
        server_thread.join(timeout=5)
    if app is not None:
        with contextlib.suppress(Exception):
            app.close()
    for fh in (serve_fh, worker_fh):
        if fh is not None:
            fh.close()
    if temp_root is not None:
        shutil.rmtree(temp_root, ignore_errors=True)
    with contextlib.suppress(Exception):
        _drop_disposable_database(base_dsn, disposable_db)


def _serve_and_wait() -> int:
    base_dsn = os.environ.get(_TEST_DB_ENV, "").strip()
    if not base_dsn:
        print(f"{_TEST_DB_ENV} is required and must be non-empty", file=sys.stderr, flush=True)
        return 1

    disposable_db, disposable_dsn = _create_disposable_database(base_dsn)
    temp_root: Path | None = None
    serve_fh: Any = None
    banner_out: Any = None
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    app: App | None = None
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None
    worker_proc: subprocess.Popen[bytes] | None = None
    worker_fh: Any = None
    try:
        apply_and_verify_migrations(disposable_dsn)
        temp_root, logs_dir, state_dir, blobs_dir, repo_dir, serve_log, worker_log = _prepare_runtime_dirs()
        base_commit, _tree_sha = _init_git_repo(repo_dir)
        port = _find_free_port()
        pepper_bytes = hashlib.sha256(b"planner-e2e-token-pepper").digest()
        settings: dict[str, Any] = {
            "storage.postgres.dsn": disposable_dsn,
            "auth.token_pepper": pepper_bytes,
            "storage.state_dir": str(state_dir),
            "storage.blobs_root": str(blobs_dir),
            "api.bind": f"127.0.0.1:{port}",
            "api.allowed_hosts": [f"127.0.0.1:{port}", "127.0.0.1", f"localhost:{port}", "localhost"],
        }

        serve_fh = serve_log.open("a", encoding="utf-8")
        # Reserve the original stdout pipe strictly for the single ReadyInstance JSON banner;
        # route all bus/uvicorn/logging output to serve.stderr.
        banner_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
        sys.stdout = serve_fh
        sys.stderr = serve_fh

        app = _install_e2e_settings_sections(
            build_app(
                backend="postgres",
                settings_overrides=settings,
                web_auth=WebAuthConfig(mode="admin_login"),
            )
        )
        seeded = _seed_instance(app, pepper_bytes=pepper_bytes, repo_dir=repo_dir, base_commit=base_commit)
        asgi_app = create_app(app, settings=settings, web_auth=WebAuthConfig(mode="admin_login"))
        server = uvicorn.Server(
            uvicorn.Config(
                asgi_app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                access_log=False,
                log_config=None,
                lifespan="on",
            )
        )
        server_thread = threading.Thread(target=server.run, name="planner-e2e-uvicorn", daemon=True)
        server_thread.start()

        base_url = f"http://127.0.0.1:{port}"
        _wait_for_server(base_url, timeout_seconds=20.0)
        serve_fh.write(f"[serve] listening on {base_url}\n")
        serve_fh.flush()
        worker_proc, worker_fh = _spawn_worker_process(
            base_url=base_url,
            seeded=seeded,
            repo_dir=repo_dir,
            base_commit=base_commit,
            worker_log=worker_log,
        )
        banner = {
            "backend": base_url,
            "token": seeded["token"],
            "workspaceId": seeded["workspaceId"],
            "projectId": seeded["projectId"],
            "logsDirectory": str(logs_dir),
        }
        with _shutdown_signal_handler() as wait_for_shutdown:
            banner_out.write(json.dumps(banner) + "\n")
            banner_out.flush()
            wait_for_shutdown()
        return 0
    finally:
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        _shutdown_launcher_resources(
            banner_out=banner_out,
            worker_proc=worker_proc,
            server=server,
            server_thread=server_thread,
            app=app,
            serve_fh=serve_fh,
            worker_fh=worker_fh,
            temp_root=temp_root,
            base_dsn=base_dsn,
            disposable_db=disposable_db,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Playwright PostgreSQL planner E2E launcher")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--base-url")
    parser.add_argument("--token")
    parser.add_argument("--workspace-id")
    parser.add_argument("--host-id")
    parser.add_argument("--worker-id")
    parser.add_argument("--repo-dir")
    parser.add_argument("--repository-id")
    parser.add_argument("--base-commit")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.worker:
        return _run_worker_loop(
            base_url=str(args.base_url),
            token=str(args.token),
            workspace_id=str(args.workspace_id),
            host_id=str(args.host_id),
            worker_id=str(args.worker_id),
            repo_dir=Path(str(args.repo_dir)),
            repository_id=str(args.repository_id),
            base_commit=str(args.base_commit),
        )
    return _serve_and_wait()


if __name__ == "__main__":
    raise SystemExit(main())
