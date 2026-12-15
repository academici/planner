"""Integration tests for planner HTTP API, ETag/If-Match, SSE cursors, project hooks, stdio MCP,
assignment-scoped HTTP Stage MCP (POST /api/v1/worker/assignments/{id}/mcp), and tools/gen.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from planner.bootstrap import App, build_memory_app
from planner.entrypoints.api import create_app
from planner.entrypoints.mcp import McpSession, serve
from planner.kernel.actor import Actor, PrincipalKind, TokenGrant
from planner.kernel.ids import (
    AttemptId,
    HostId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import Role
from planner.modules.access.domain.token import (
    ASSIGNMENT_PERMISSION_CEILING,
    ApiToken,
    TokenId,
    TokenKind,
    generate_secret,
    hash_secret,
)
from planner.modules.access.generated.settings import AccessAuditSettings, AccessTokensSettings
from planner.modules.access.ports import MembershipRepository, PrincipalRepository, TokenRepository
from planner.modules.access.public import (
    AccessSettings,
    create_worker_principal,
    issue_assignment_token,
    revoke_principal_tokens,
)
from planner.modules.execution.domain.models import (
    Assignment,
    AssignmentLease,
    AssignmentState,
    Attempt,
    AttemptStage,
    AttemptState,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    StageState,
    TaskKind,
    TaskStatus,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.workspace.domain.project import Project, ProjectState
from planner.modules.workspace.domain.slug import Slug
from planner.modules.workspace.domain.workspace import Workspace, WorkspaceState
from planner.modules.workspace.ports import ProjectRepository, WorkspaceRepository

_PEPPER = b"test-planner-api-pepper-32bytes!"


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self._now = current

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 101) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


@dataclass(frozen=True, slots=True)
class _HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


async def _asgi_call(
    asgi_app: Any,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: bytes | dict[str, Any] | None = None,
    query: str = "",
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> _HttpResponse:
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8765")]
    payload_bytes = b""
    if isinstance(body, dict):
        payload_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
        if not headers or not any(k.lower() == "content-type" for k in headers):
            raw_headers.append((b"content-type", b"application/json"))
    elif isinstance(body, bytes):
        payload_bytes = body
    if headers:
        for k, v in headers.items():
            if k.lower() == "host":
                raw_headers = [(hk, hv) for hk, hv in raw_headers if hk != b"host"]
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if payload_bytes and not any(k == b"content-length" for k, _ in raw_headers):
        raw_headers.append((b"content-length", str(len(payload_bytes)).encode("ascii")))

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": client,
        "server": ("127.0.0.1", 8765),
    }
    sent_body = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": payload_bytes, "more_body": False}
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for k, v in message.get("headers", ()):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(bytes(chunk))

    await asgi_app(scope, receive, send)
    return _HttpResponse(status=status, headers=resp_headers, body=b"".join(chunks))


def _req(
    asgi_app: Any,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: bytes | dict[str, Any] | None = None,
    query: str = "",
) -> _HttpResponse:
    return asyncio.run(_asgi_call(asgi_app, method, path, headers=headers, body=body, query=query))


@dataclass
class _FixtureEnv:
    app: App
    asgi: Any
    clock: _FakeClock
    entropy: _StaticEntropy
    workspace_id: WorkspaceId
    project_id: ProjectId
    owner_id: PrincipalId
    owner_token: str
    worker_id: WorkerId
    worker_principal_id: PrincipalId
    worker_token: str
    host_id: HostId
    run_id: RunId
    task_id: TaskId
    attempt_id: AttemptId
    assignment_id: UUID
    stage_record_id: UUID
    fencing_token: int
    assignment_token: str
    other_assignment_token: str


def _build_env() -> _FixtureEnv:
    clock = _FakeClock(datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC))
    entropy = _StaticEntropy()
    app = build_memory_app(clock=clock, entropy=entropy, pepper=_PEPPER)
    now = clock.now()

    owner_id = PrincipalId(app.ids.new_id())
    workspace_id = WorkspaceId(app.ids.new_id())
    project_id = ProjectId(app.ids.new_id())
    worker_id = WorkerId(app.ids.new_id())
    host_id = HostId(app.ids.new_id())
    run_id = RunId(app.ids.new_id())
    task_id = TaskId(app.ids.new_id())
    attempt_id = AttemptId(app.ids.new_id())
    assignment_id = app.ids.new_id()
    other_assignment_id = app.ids.new_id()
    step_id = app.ids.new_id()
    stage_record_id = app.ids.new_id()
    fencing_token = 1

    owner_secret = generate_secret(entropy.bytes)
    assign_secret = generate_secret(entropy.bytes)
    other_assign_secret = generate_secret(entropy.bytes)

    meta = RequestMeta("seed-integration", Surface.TEST, None, now)
    with app.uow_factory(meta, readonly=False) as uow:
        scopes = uow.repo(ScopeRegistry)
        scopes.create(
            ScopeId(workspace_id),
            ScopeKind.WORKSPACE,
            parent=ScopeId(app.instance_id),
            workspace_id=workspace_id,
        )
        scopes.create(
            ScopeId(project_id), ScopeKind.PROJECT, parent=ScopeId(workspace_id), workspace_id=workspace_id
        )
        scopes.create(ScopeId(run_id), ScopeKind.RUN, parent=ScopeId(project_id), workspace_id=workspace_id)

        uow.repo(WorkspaceRepository).add(
            Workspace(
                id=workspace_id,
                slug=Slug("demo-ws"),
                title="Demo Workspace",
                state=WorkspaceState.ACTIVE,
                row_version=1,
                created_at=now,
            )
        )
        uow.repo(ProjectRepository).add(
            Project(
                id=project_id,
                workspace_id=workspace_id,
                slug=Slug("demo-proj"),
                title="Demo Project",
                description="Integration test project",
                state=ProjectState.ACTIVE,
                row_version=1,
                created_at=now,
            )
        )

        # Owner principal + personal token
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="Owner",
                state=PrincipalState.ACTIVE,
                row_version=1,
                created_at=now,
                created_by=None,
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
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=ScopeId(workspace_id),
                principal_id=owner_id,
                role=Role.OWNER,
                granted_by=owner_id,
                granted_at=now,
            )
        )
        uow.repo(TokenRepository).add(
            ApiToken(
                id=TokenId(app.ids.new_id()),
                principal_id=owner_id,
                kind=TokenKind.PERSONAL,
                name="owner-pat",
                prefix=owner_secret.prefix,
                secret_hash=hash_secret(owner_secret, _PEPPER),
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

        # Worker principal + worker token bound to worker_id
        owner_actor = Actor(owner_id, PrincipalKind.HUMAN, "Owner")
        access_settings = AccessSettings(
            tokens=AccessTokensSettings(
                default_ttl_days=30,
                max_ttl_days=365,
                worker_ttl_hours=24,
                worker_rotate_before_hours=4,
                rotation_grace_minutes=15,
                assignment_permissions=("project.read", "run.read", "step.note", "memory.read"),
                assignment_ttl_slack_seconds=60,
            ),
            audit=AccessAuditSettings(record_allowed=False),
        )
        worker_principal_id, worker_token_id, worker_token_text = create_worker_principal(
            uow,
            display_name="worker-1",
            workspace_scope_id=ScopeId(workspace_id),
            issuer=owner_actor,
            worker_id=worker_id,
            token_name="worker-1-token",
            pepper=_PEPPER,
            entropy=entropy.bytes,
            now=now,
            settings=access_settings,
        )

        # Seed active Run + Task + Attempt + Assignment + Lease + Running Stage
        seed_plan_id = PlanId(app.ids.new_id())
        seed_revision_id = RevisionId(app.ids.new_id())
        run = Run(
            id=run_id,
            workspace_id=workspace_id,
            project_id=project_id,
            scope_id=ScopeId(run_id),
            kind=RunKind.PLAN,
            status=RunStatus.RUNNING,
            plan_id=seed_plan_id,
            revision_id=seed_revision_id,
            spec_id="spec-1",
            spec_digest="sha256:" + "a" * 64,
            created_by=owner_id,
            created_at=now,
            updated_at=now,
            max_units=2,
        )
        uow.repo(RunRepository).add(run)
        task = RunTask(
            id=task_id,
            run_id=run_id,
            workspace_id=workspace_id,
            plan_id=seed_plan_id,
            revision_id=seed_revision_id,
            spec_entity_id=None,
            spec_entity_kind=None,
            display_key="P1.1",
            position=0,
            kind=TaskKind.ITEM,
            status=TaskStatus.EXECUTING,
            work_kind="code",
            profile="implementer",
            review_mode="required",
            review_profile="code-reviewer",
            declared_write_scope=({"mount": "main", "pattern": "src/protected/**"},),
            checks=(),
            task_digest="sha256:" + "b" * 64,
            current_attempt_id=attempt_id,
            attempt_count=1,
            fencing_epoch=fencing_token,
            last_activity_at=now,
        )
        uow.repo(RunTaskRepository).add_many((task,), ())
        attempt = Attempt(
            id=attempt_id,
            run_id=run_id,
            task_id=task_id,
            attempt_no=1,
            state=AttemptState.RUNNING,
            started_at=now,
        )
        uow.repo(AttemptRepository).add(attempt)
        assignment = Assignment(
            id=assignment_id,
            workspace_id=workspace_id,
            run_id=run_id,
            task_id=task_id,
            attempt_id=attempt_id,
            worker_id=worker_id,
            host_id=host_id,
            fencing_token=fencing_token,
            state=AssignmentState.ACTIVE,
            claimed_at=now,
        )
        lease = AssignmentLease(
            assignment_id=assignment_id,
            fencing_token=fencing_token,
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=300),
        )
        uow.repo(AssignmentRepository).add(assignment, lease)
        stage = AttemptStage(
            id=stage_record_id,
            run_id=run_id,
            task_id=task_id,
            attempt_id=attempt_id,
            stage_id="implement",
            stage_type="agent_work",
            round_no=1,
            state=StageState.RUNNING,
            fencing_token=fencing_token,
            started_at=now,
            seq=1,
        )
        uow.repo(AttemptRepository).add_stage(stage)

        # Issue assignment tokens for assignment_id and another unrelated assignment_id
        worker_actor = Actor(
            worker_principal_id,
            PrincipalKind.WORKER,
            "worker-1",
            grant=TokenGrant(
                token_id=worker_token_id,
                kind="worker",
                scope_id=ScopeId(workspace_id),
                permissions=None,
                worker_id=worker_id,
            ),
        )
        issue_assignment_token(
            uow,
            worker=worker_actor,
            secret=assign_secret,
            run_scope_id=ScopeId(run_id),
            assignment_id=assignment_id,
            step_id=step_id,
            expires_at=now + timedelta(seconds=300),
            permissions=frozenset(
                ASSIGNMENT_PERMISSION_CEILING
                & {"project.read", "run.read", "plan.read", "step.note", "memory.read", "memory.write"}
            ),
            pepper=_PEPPER,
            now=now,
        )
        issue_assignment_token(
            uow,
            worker=worker_actor,
            secret=other_assign_secret,
            run_scope_id=ScopeId(run_id),
            assignment_id=other_assignment_id,
            step_id=app.ids.new_id(),
            expires_at=now + timedelta(seconds=300),
            permissions=frozenset({"project.read", "run.read", "step.note"}),
            pepper=_PEPPER,
            now=now,
        )
        uow.commit()

    asgi = create_app(app, settings={"api.sse.poll_ms": 20, "api.sse.heartbeat_seconds": 1})
    return _FixtureEnv(
        app=app,
        asgi=asgi,
        clock=clock,
        entropy=entropy,
        workspace_id=workspace_id,
        project_id=project_id,
        owner_id=owner_id,
        owner_token=str(owner_secret),
        worker_id=worker_id,
        worker_principal_id=worker_principal_id,
        worker_token=worker_token_text,
        host_id=host_id,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        assignment_id=assignment_id,
        stage_record_id=stage_record_id,
        fencing_token=fencing_token,
        assignment_token=str(assign_secret),
        other_assignment_token=str(other_assign_secret),
    )


def _auth(token: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if extra:
        headers.update(extra)
    return headers


def test_health_openapi_and_problem_json_boundary() -> None:
    env = _build_env()

    live = _req(env.asgi, "GET", "/health/live")
    assert live.status == 200
    assert live.json()["status"] == "live"
    assert "x-request-id" in live.headers

    ready = _req(env.asgi, "GET", "/health/ready")
    assert ready.status == 200
    assert ready.json()["status"] == "ready"

    spec = _req(env.asgi, "GET", "/api/v1/openapi.json")
    assert spec.status == 200
    doc = spec.json()
    assert doc["openapi"] == "3.1.0"
    assert "/api/v1/worker/assignments/{assignment_id}/mcp" in doc["paths"]
    assert "/api/v1/events" in doc["paths"]
    assert "/api/v1/projects/{project_id}/hooks/plan-guard" in doc["paths"]

    unauth = _req(env.asgi, "GET", "/api/v1/whoami")
    assert unauth.status == 401
    assert unauth.headers["content-type"].startswith("application/problem+json")
    assert unauth.headers["www-authenticate"] == "Bearer"
    problem = unauth.json()
    assert problem["code"] == "UNAUTHENTICATED"
    assert problem["type"] == "urn:planner:error:UNAUTHENTICATED"
    assert problem["instance"] == "/api/v1/whoami"

    bad_host = _req(env.asgi, "GET", "/health/live", headers={"Host": "evil.example.com"})
    assert bad_host.status == 403
    assert bad_host.json()["code"] == "HOST_REJECTED"

    old_client = _req(
        env.asgi,
        "GET",
        "/api/v1/whoami",
        headers=_auth(env.owner_token, {"Planner-Client-Version": "0.0.1"}),
    )
    assert old_client.status == 426
    assert old_client.json()["code"] == "CLIENT_TOO_OLD"


def test_assignment_token_cannot_call_worker_claim_or_heartbeat_routes() -> None:
    """Acceptance criterion: Assignment token MUST get 403 on worker claim/heartbeat routes."""
    env = _build_env()

    # 1. Worker heartbeat -> 403 FORBIDDEN for assignment token
    res_hb = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/heartbeat",
        headers=_auth(env.assignment_token),
        body={"worker_id": str(env.worker_id)},
    )
    assert res_hb.status == 403
    assert res_hb.headers["content-type"].startswith("application/problem+json")
    assert res_hb.json()["code"] == "FORBIDDEN"

    # 2. Worker assignment claim -> 403 FORBIDDEN for assignment token
    res_claim = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.assignment_token),
        body={
            "run_id": str(env.run_id),
            "worker_id": str(env.worker_id),
            "host_id": str(env.host_id),
        },
    )
    assert res_claim.status == 403
    assert res_claim.json()["code"] == "FORBIDDEN"

    # 3. Assignment lease heartbeat -> 403 FORBIDDEN for assignment token
    res_assign_hb = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{env.assignment_id}/heartbeat",
        headers=_auth(env.assignment_token),
        body={"fencing_token": env.fencing_token},
    )
    assert res_assign_hb.status == 403
    assert res_assign_hb.json()["code"] == "FORBIDDEN"

    # 4. Release assignment -> 403 FORBIDDEN for assignment token
    res_rel = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{env.assignment_id}/release",
        headers=_auth(env.assignment_token),
        body={"fencing_token": env.fencing_token},
    )
    assert res_rel.status == 403
    assert res_rel.json()["code"] == "FORBIDDEN"

    # Contrast: genuine worker token succeeds on assignment lease heartbeat with matching fencing_token
    ok_hb = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{env.assignment_id}/heartbeat",
        headers=_auth(env.worker_token),
        body={"fencing_token": env.fencing_token, "lease_ttl_seconds": 600},
    )
    assert ok_hb.status == 200
    assert ok_hb.json()["fencing_token"] == env.fencing_token

    # Stale fencing_token on worker heartbeat is rejected with 409 LEASE_LOST
    stale_hb = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{env.assignment_id}/heartbeat",
        headers=_auth(env.worker_token),
        body={"fencing_token": env.fencing_token + 99},
    )
    assert stale_hb.status == 409
    assert stale_hb.json()["code"] == "LEASE_LOST"


def test_http_stage_mcp_live_verify_stage_access_and_rejection_boundaries() -> None:
    """Acceptance criterion: HTTP Stage MCP enforces live VerifyStageAccess and fencing_token."""
    env = _build_env()
    mcp_path = f"/api/v1/worker/assignments/{env.assignment_id}/mcp"
    stage_headers = {
        "X-Planner-Fencing-Token": str(env.fencing_token),
        "X-Planner-Stage-Record-Id": str(env.stage_record_id),
    }

    # 1. Valid worker token + live fencing_token -> initialize, tools/list, tools/call succeed
    init_res = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    )
    assert init_res.status == 200
    assert init_res.json()["result"]["serverInfo"]["name"] == "planner"

    list_res = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert list_res.status == 200
    tool_names = {item["name"] for item in list_res.json()["result"]["tools"]}
    assert "planner_record_note" in tool_names
    assert "planner_ask_question" in tool_names

    call_res = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, stage_headers),
        body={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "planner_record_note", "arguments": {"note": "Stage check passed"}},
        },
    )
    assert call_res.status == 200
    rpc_result = call_res.json()["result"]
    assert rpc_result["isError"] is False
    parsed_note = json.loads(rpc_result["content"][0]["text"])
    assert parsed_note["assignment_id"] == str(env.assignment_id)

    # 2. Assignment token bound to this assignment also works on Stage MCP; foreign assignment token gets 403
    assign_ok = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.assignment_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 4, "method": "ping", "params": {}},
    )
    assert assign_ok.status == 200
    assert assign_ok.json()["result"] == {}

    foreign_assign = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.other_assignment_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 5, "method": "ping", "params": {}},
    )
    assert foreign_assign.status == 403
    assert foreign_assign.json()["code"] == "FORBIDDEN"

    # 3. Personal/human token is rejected on assignment Stage MCP (403)
    owner_denied = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.owner_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 6, "method": "ping", "params": {}},
    )
    assert owner_denied.status == 403
    assert owner_denied.json()["code"] == "FORBIDDEN"

    # 4. Stale / mismatched fencing_token rejected (409 LEASE_LOST)
    stale_fencing = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, {"X-Planner-Fencing-Token": str(env.fencing_token + 1)}),
        body={"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
    )
    assert stale_fencing.status == 409
    assert stale_fencing.json()["code"] == "LEASE_LOST"

    # 5. Live VerifyStageAccess GET endpoint succeeds for valid token/fencing
    verify_ok = _req(
        env.asgi,
        "GET",
        f"/api/v1/worker/stages/{env.stage_record_id}/access",
        headers=_auth(env.worker_token),
        query=f"assignment_id={env.assignment_id}&fencing_token={env.fencing_token}",
    )
    assert verify_ok.status == 200
    assert verify_ok.json()["admitted"] is True

    # 6. Expired lease -> rejected on POST /api/v1/worker/assignments/{id}/mcp (409 LEASE_LOST)
    env.clock.advance(timedelta(seconds=301))
    expired_res = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {}},
    )
    assert expired_res.status == 409
    assert expired_res.json()["code"] == "LEASE_LOST"


def test_http_stage_mcp_rejects_revoked_worker_permissions_and_revoked_token() -> None:
    """Acceptance criterion: Worker token with revoked permissions or revoked credential is rejected."""
    env = _build_env()
    mcp_path = f"/api/v1/worker/assignments/{env.assignment_id}/mcp"
    stage_headers = {"X-Planner-Fencing-Token": str(env.fencing_token)}

    # Revoke worker workspace membership (removes worker.claim / project.read)
    meta = RequestMeta("revoke-worker-membership", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=False) as uow:
        uow.repo(MembershipRepository).delete(ScopeId(env.workspace_id), env.worker_principal_id)
        uow.commit()

    revoked_perm = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}},
    )
    assert revoked_perm.status == 403
    assert revoked_perm.json()["code"] == "FORBIDDEN"

    # Now revoke worker token itself -> 401 UNAUTHENTICATED
    with env.app.uow_factory(meta, readonly=False) as uow:
        revoke_principal_tokens(
            uow, env.worker_principal_id, by=env.owner_id, now=env.clock.now(), disable=False
        )
        uow.commit()

    revoked_tok = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, stage_headers),
        body={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
    )
    assert revoked_tok.status == 401
    assert revoked_tok.json()["code"] == "UNAUTHENTICATED"


def test_etag_and_if_match_conflict_preserves_data() -> None:
    """Acceptance criterion: If-Match conflict returns 409/412 without data loss."""
    env = _build_env()

    created = _req(
        env.asgi,
        "POST",
        "/api/v1/plans",
        headers=_auth(env.owner_token, {"Idempotency-Key": "idem-plan-etag-1"}),
        body={"project_id": str(env.project_id), "title": "Initial Plan"},
    )
    assert created.status == 201
    plan_id = created.json()["plan_id"]

    opened = _req(
        env.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/drafts",
        headers=_auth(env.owner_token, {"Idempotency-Key": "idem-draft-etag-1"}),
        body={},
    )
    assert opened.status == 201
    assert opened.headers["etag"] == 'W/"v1"'
    draft_id = opened.json()["draft_id"]

    # Conditional GET with matching If-None-Match -> 304 Not Modified
    not_modified = _req(
        env.asgi,
        "GET",
        f"/api/v1/plans/{plan_id}/drafts/{draft_id}",
        headers=_auth(env.owner_token, {"If-None-Match": 'W/"v1"'}),
    )
    assert not_modified.status == 304

    # Missing If-Match on PATCH -> 428 PRECONDITION_REQUIRED
    missing_precond = _req(
        env.asgi,
        "PATCH",
        f"/api/v1/plans/{plan_id}/drafts/{draft_id}",
        headers=_auth(env.owner_token, {"Content-Type": "application/merge-patch+json"}),
        body={"title": "Should not apply"},
    )
    assert missing_precond.status == 428
    assert missing_precond.json()["code"] == "PRECONDITION_REQUIRED"

    # Valid PATCH with If-Match: W/"v1" -> 200, edit_version advances to 2
    saved_v2 = _req(
        env.asgi,
        "PATCH",
        f"/api/v1/plans/{plan_id}/drafts/{draft_id}",
        headers=_auth(
            env.owner_token,
            {"Content-Type": "application/merge-patch+json", "If-Match": 'W/"v1"'},
        ),
        body={"title": "Updated Plan V2"},
    )
    assert saved_v2.status == 200
    assert saved_v2.headers["etag"] == 'W/"v2"'
    assert saved_v2.json()["edit_version"] == 2

    # Conflicting PATCH with stale If-Match: W/"v1" -> 409 VERSION_CONFLICT (no data loss!)
    conflict = _req(
        env.asgi,
        "PATCH",
        f"/api/v1/plans/{plan_id}/drafts/{draft_id}",
        headers=_auth(
            env.owner_token,
            {"Content-Type": "application/merge-patch+json", "If-Match": 'W/"v1"'},
        ),
        body={"title": "Stale Overwrite Attempt"},
    )
    assert conflict.status in {409, 412}
    assert conflict.headers["content-type"].startswith("application/problem+json")
    assert conflict.json()["code"] == "VERSION_CONFLICT"

    # Verify v2 draft content is completely intact
    fetched = _req(
        env.asgi,
        "GET",
        f"/api/v1/plans/{plan_id}/drafts/{draft_id}",
        headers=_auth(env.owner_token),
    )
    assert fetched.status == 200
    assert fetched.headers["etag"] == 'W/"v2"'
    assert fetched.json()["edit_version"] == 2
    assert fetched.json()["document"]["title"] == "Updated Plan V2"


def _parse_sse_frames(text: str) -> list[dict[str, str]]:
    frames: list[dict[str, str]] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, str] = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            key, sep, val = line.partition(":")
            if sep:
                frame[key.strip()] = val.strip()
        if frame:
            frames.append(frame)
    return frames


def test_sse_cursor_recovery_and_live_permission_recheck() -> None:
    """Acceptance criterion: SSE recovers missed events by cursor and rechecks permissions."""
    env = _build_env()

    # Generate multiple durable workspace events via plan creations
    r1 = _req(
        env.asgi,
        "POST",
        "/api/v1/plans",
        headers=_auth(env.owner_token, {"Idempotency-Key": "idem-sse-plan-1"}),
        body={"project_id": str(env.project_id), "title": "Plan Alpha"},
    )
    assert r1.status == 201
    r2 = _req(
        env.asgi,
        "POST",
        "/api/v1/plans",
        headers=_auth(env.owner_token, {"Idempotency-Key": "idem-sse-plan-2"}),
        body={"project_id": str(env.project_id), "title": "Plan Beta"},
    )
    assert r2.status == 201

    # Full snapshot from cursor 0
    full_sse = _req(
        env.asgi,
        "GET",
        "/api/v1/events",
        headers=_auth(env.owner_token),
        query=f"workspace_id={env.workspace_id}&after=0&snapshot=true",
    )
    assert full_sse.status == 200
    assert full_sse.headers["content-type"].startswith("text/event-stream")
    frames = _parse_sse_frames(full_sse.text)
    event_frames = [f for f in frames if "event" in f and f["event"] != "cursor"]
    assert len(event_frames) >= 2
    first_seq = int(event_frames[0]["id"])
    last_seq = int(event_frames[-1]["id"])
    assert last_seq > first_seq

    # Reconnect with Last-Event-ID = first_seq -> restores only subsequent events!
    resumed_sse = _req(
        env.asgi,
        "GET",
        "/api/v1/events",
        headers=_auth(env.owner_token, {"Last-Event-ID": str(first_seq)}),
        query=f"workspace_id={env.workspace_id}&snapshot=true",
    )
    assert resumed_sse.status == 200
    resumed_frames = [
        f for f in _parse_sse_frames(resumed_sse.text) if "event" in f and f["event"] != "cursor"
    ]
    assert len(resumed_frames) >= 1
    assert all(int(f["id"]) > first_seq for f in resumed_frames)
    assert int(resumed_frames[-1]["id"]) == last_seq

    # Filtered SSE emits explicit cursor control frame when events are skipped by type filter
    filtered_sse = _req(
        env.asgi,
        "GET",
        "/api/v1/events",
        headers=_auth(env.owner_token),
        query=f"workspace_id={env.workspace_id}&after=0&types=NoSuchEvent&snapshot=true",
    )
    assert filtered_sse.status == 200
    cursor_frames = [f for f in _parse_sse_frames(filtered_sse.text) if f.get("event") == "cursor"]
    assert any(int(f["id"]) == last_seq for f in cursor_frames)

    # Open a live (non-snapshot) SSE stream as worker, then revoke worker membership mid-stream
    # -> stream terminates cleanly on the live recheck without delivering subsequent events!
    async def _run_live_revocation() -> tuple[int, str]:
        chunks: list[bytes] = []
        status_holder = [0]
        received_first = asyncio.Event()

        first_recv = True

        async def _receive() -> dict[str, Any]:
            nonlocal first_recv
            if first_recv:
                first_recv = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.sleep(5.0)
            return {"type": "http.disconnect"}

        async def _send(message: Mapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder[0] = int(message["status"])
            elif message["type"] == "http.response.body":
                body = bytes(message.get("body", b""))
                if body:
                    chunks.append(body)
                    if b"id:" in body:
                        received_first.set()

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/events",
            "raw_path": b"/api/v1/events",
            "query_string": f"workspace_id={env.workspace_id}&after=0".encode(),
            "headers": [
                (b"host", b"127.0.0.1:8765"),
                (b"authorization", f"Bearer {env.worker_token}".encode()),
            ],
            "client": ("127.0.0.1", 50001),
            "server": ("127.0.0.1", 8765),
        }
        stream_task = asyncio.create_task(env.asgi(scope, _receive, _send))
        await asyncio.wait_for(received_first.wait(), timeout=2.0)

        # Revoke worker workspace membership mid-stream and publish another event
        meta = RequestMeta("revoke-worker-sse", Surface.TEST, None, env.clock.now())
        with env.app.uow_factory(meta, readonly=False) as uow:
            uow.repo(MembershipRepository).delete(ScopeId(env.workspace_id), env.worker_principal_id)
            uow.commit()
        await asyncio.wait_for(stream_task, timeout=2.0)
        return status_holder[0], b"".join(chunks).decode("utf-8")

    live_status, live_body = asyncio.run(_run_live_revocation())
    assert live_status == 200
    assert "retry: 3000" in live_body

    # Reconnect after revocation -> SSE immediately denies access (403 FORBIDDEN)
    denied_sse = _req(
        env.asgi,
        "GET",
        "/api/v1/events",
        headers=_auth(env.worker_token),
        query=f"workspace_id={env.workspace_id}&after=0&snapshot=true",
    )
    assert denied_sse.status == 403
    assert denied_sse.json()["code"] == "FORBIDDEN"


def test_project_hooks_and_stdio_mcp_server() -> None:
    env = _build_env()

    # Project hooks: plan_guard denies touching path owned by active run task
    guard_deny = _req(
        env.asgi,
        "POST",
        f"/api/v1/projects/{env.project_id}/hooks/plan-guard",
        headers=_auth(env.owner_token),
        body={"target_paths": ["src/protected/file.py"], "mode": "strict"},
    )
    assert guard_deny.status == 200
    assert guard_deny.json()["verdict"] == "deny"

    guard_allow = _req(
        env.asgi,
        "POST",
        f"/api/v1/projects/{env.project_id}/hooks/plan-guard",
        headers=_auth(env.owner_token),
        body={"target_paths": ["docs/readme.md"], "mode": "strict"},
    )
    assert guard_allow.status == 200
    assert guard_allow.json()["verdict"] == "allow"

    session_ctx = _req(
        env.asgi,
        "GET",
        f"/api/v1/projects/{env.project_id}/hooks/session-context",
        headers=_auth(env.owner_token),
    )
    assert session_ctx.status == 200
    assert session_ctx.json()["verdict"] == "context"

    run_rep = _req(
        env.asgi,
        "GET",
        f"/api/v1/runs/{env.run_id}/hooks/run-report",
        headers=_auth(env.owner_token),
    )
    assert run_rep.status == 200
    assert run_rep.json()["run_id"] == str(env.run_id)
    assert run_rep.json()["total_tasks"] == 1

    # Stdio MCP server round-trip over NDJSON
    actor = env.app.authenticate(env.owner_token)
    client = env.app.client(actor=actor, surface=Surface.MCP)
    session = McpSession.open(client, project_id=env.project_id, app=env.app)
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "planner_plan_list", "arguments": {}},
                    }
                ),
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()
    exit_code = serve(env.app, session, stdin, stdout)
    assert exit_code == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert [msg["id"] for msg in lines] == [1, 2, 3]
    assert lines[0]["result"]["serverInfo"]["name"] == "planner"
    assert any(t["name"] == "planner_plan_list" for t in lines[1]["result"]["tools"])
    assert lines[2]["result"]["isError"] is False


def test_codegen_and_schema_check_pass_cleanly(tmp_path: Path) -> None:
    """Acceptance criterion: tools/gen.py --check and tools/schema_check.py pass cleanly."""
    repo_root = Path(__file__).resolve().parents[2]
    gen_proc = subprocess.run(
        [sys.executable, str(repo_root / "tools/gen.py"), "--check"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gen_proc.returncode == 0, gen_proc.stderr

    check_proc = subprocess.run(
        [sys.executable, str(repo_root / "tools/schema_check.py"), "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_proc.returncode == 0, check_proc.stderr
    report = json.loads(check_proc.stdout)
    assert report["ok"] is True
    assert report["errors"] == []

    # Verify Python and TypeScript contract emitters produce clean output into tmp_path
    py_proc = subprocess.run(
        [sys.executable, str(repo_root / "tools/gen.py"), "--only", "python", "--out-dir", str(tmp_path)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert py_proc.returncode == 0, py_proc.stderr
    assert (tmp_path / "contracts_generated.py").is_file()

    ts_proc = subprocess.run(
        [sys.executable, str(repo_root / "tools/gen.py"), "--only", "typescript", "--out-dir", str(tmp_path)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ts_proc.returncode == 0, ts_proc.stderr
    assert (tmp_path / "contracts.ts").is_file()
    assert (tmp_path / "errors.ts").is_file()
    assert (tmp_path / "openapi.ts").is_file()
    assert "PLANNER_API_ROUTES" in (tmp_path / "openapi.ts").read_text(encoding="utf-8")

    # Verify stage MCP rejects paused/inactive run cleanly as well
    env = _build_env()
    meta = RequestMeta("pause-run", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=False) as uow:
        run = uow.repo(RunRepository).get(env.run_id)
        uow.repo(RunRepository).save(
            replace(run, status=RunStatus.PAUSED, row_version=run.row_version + 1),
            expected_version=run.row_version,
        )
        uow.commit()
    paused_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{env.assignment_id}/mcp",
        headers=_auth(env.worker_token, {"X-Planner-Fencing-Token": str(env.fencing_token)}),
        body={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
    )
    assert paused_res.status == 409
    assert paused_res.json()["code"] == "RUN_NOT_ACTIVE"
