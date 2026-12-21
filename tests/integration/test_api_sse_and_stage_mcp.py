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
from typing import Any, cast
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
    ExecutionBundle,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    StageState,
    TaskKind,
    TaskStatus,
    default_workflow_for_run_kind,
)
from planner.modules.execution.ports import (
    AssignmentRepository,
    AttemptRepository,
    ExecutionBundleRepository,
    InboxRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.execution.public import (
    AdhocRequestInput,
    build_adhoc_execution_spec,
    canonical_digest,
    expire_leases,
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
    step_id: UUID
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
        seed_spec = build_adhoc_execution_spec(
            AdhocRequestInput(request_id="spec-1", title="Seed Run", instruction_text="Seed task")
        ).to_dict()
        seed_spec["spec_id"] = "spec-1"
        seed_spec["mode"] = "plan_compiled"
        seed_spec["origin"] = {"source": "planner_revision", "ref_id": str(seed_revision_id)}
        seed_spec["spec_digest"] = canonical_digest(
            {k: v for k, v in seed_spec.items() if k != "spec_digest"}
        )
        uow.repo(ExecutionBundleRepository).add(
            ExecutionBundle(
                run_id=run_id,
                spec_id="spec-1",
                spec_digest=str(seed_spec["spec_digest"]),
                spec_document=seed_spec,
                workflow_definition=default_workflow_for_run_kind(RunKind.PLAN),
                config_snapshot={},
                config_digest=canonical_digest({}),
                policy_digest=canonical_digest({}),
                resource_pins=(),
                created_at=now,
            )
        )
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
            stage_type="agent_step",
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
        step_id=step_id,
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


def test_sse_cursor_recovery_and_live_permission_recheck() -> None:  # noqa: PLR0915 -- full SSE lifecycle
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
        post_revoke = await _asgi_call(
            env.asgi,
            "POST",
            "/api/v1/plans",
            headers=_auth(env.owner_token, {"Idempotency-Key": "idem-sse-post-revoke"}),
            body={"project_id": str(env.project_id), "title": "Secret Post-Revoke Plan"},
        )
        assert post_revoke.status == 201
        await asyncio.wait_for(stream_task, timeout=2.0)
        return status_holder[0], b"".join(chunks).decode("utf-8")

    live_status, live_body = asyncio.run(_run_live_revocation())
    assert live_status == 200
    assert "retry: 3000" in live_body
    assert "Secret Post-Revoke Plan" not in live_body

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


# ---------------------------------------------------------------------------
# Round-2 Regression Tests (B1-B3, M1-M9, N1-N2)
# ---------------------------------------------------------------------------


def _ensure_orch_native(monkeypatch: Any) -> bool:
    """Use real ``orch_native`` if importable; else install a minimal protocol-compliant test shim."""
    try:
        import importlib

        importlib.import_module("orch_native")
    except ModuleNotFoundError:
        pass
    else:
        return True

    from types import ModuleType

    fake = ModuleType("orch_native")

    def _select_ready_tasks(inputs: Mapping[str, Any], limit: int | None = None) -> list[str]:
        if inputs.get("run_status") != "running":
            return []
        max_units = int(inputs.get("max_units", 1))
        in_flight = list(inputs.get("in_flight", ()))
        remaining = max(0, max_units - len(in_flight))
        if limit is not None:
            remaining = min(remaining, int(limit))
        if remaining <= 0:
            return []
        ready = [t for t in inputs.get("tasks", ()) if t.get("status") == "ready"]
        ready.sort(key=lambda t: (int(t.get("position", 0)), str(t.get("id", ""))))
        return [str(t["id"]) for t in ready[:remaining]]

    def _decide_advance(
        state: Mapping[str, Any],
        workflow: Mapping[str, Any],
        _policy: Mapping[str, Any],
        now: str,
        *,
        expected_state_version: int | None = None,
    ) -> dict[str, Any]:
        task = state["task"]
        row_ver = int(task["row_version"])
        if expected_state_version is not None and row_ver != expected_state_version:
            raise ValueError(f"VERSION_CONFLICT: expected {expected_state_version}, got {row_ver}")
        history = list(state.get("history", ()))
        completed_stages = {
            entry["record"]["stage_id"]
            for entry in history
            if entry["record"].get("state") in {"completed", "succeeded"}
        }
        stages = [st for st in workflow.get("stages", ()) if task["kind"] in st.get("for_kinds", ())]
        next_stage = next((st for st in stages if st["id"] not in completed_stages), None)
        if next_stage is not None:
            return {
                "schema_version": "v1",
                "task_key": task["display_key"],
                "expected_state_version": row_ver,
                "action": "run_stage",
                "advance_rule": "next_stage",
                "stage_id": next_stage["id"],
                "round_no": 1,
                "reason_codes": [],
                "blocking_code": None,
                "cause_refs": [],
                "decided_at": now,
            }
        return {
            "schema_version": "v1",
            "task_key": task["display_key"],
            "expected_state_version": row_ver,
            "action": "accept",
            "advance_rule": "all_stages_succeeded",
            "stage_id": None,
            "round_no": None,
            "reason_codes": [],
            "blocking_code": None,
            "cause_refs": [],
            "decided_at": now,
        }

    def _verify_finalization(req: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "manifest": {
                **dict(req["stored_draft"]),
                "state": "final",
                "mode": "budgeted",
                "task_digest": "sha256:" + "c" * 64,
                "prompt_digest": req["rendered_prompt_digest"],
                "total_tokens_estimate": int(req["claimed_selection"].get("total_tokens", 128)),
            },
            "host_rows": list(req["host_meta"]),
            "finalization_digest": req["expected_finalization_digest"],
        }

    def _estimate_tokens(text: str) -> int:
        if not text:
            return 0
        cyr = sum(1 for ch in text if "\u0400" <= ch <= "\u04ff")
        non_ws = sum(1 for ch in text if not ch.isspace())
        chars_per_tok = 2.0 if non_ws > 0 and (cyr / non_ws) >= 0.25 else 4.0
        return max(1, int((len(text) + chars_per_tok - 1) // chars_per_tok))

    fake.select_ready_tasks = _select_ready_tasks  # type: ignore[attr-defined]
    fake.decide_advance = _decide_advance  # type: ignore[attr-defined]
    fake.verify_finalization = _verify_finalization  # type: ignore[attr-defined]
    fake.estimate_tokens = _estimate_tokens  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "orch_native", fake)
    return False


def _make_orch_worker_runtime_secret(seed: int) -> str:
    """Generate an ``orch-worker`` wire secret (``skm_live_<8 b32>_<43 b64url>_<8 hex crc32>``)."""
    import base64
    from zlib import crc32

    entropy = bytes(((seed + i * 31) % 256) for i in range(37))
    prefix = base64.b32encode(entropy[:5]).decode("ascii").lower()[:8]
    random = base64.urlsafe_b64encode(entropy[5:]).decode("ascii").rstrip("=")
    body = f"skm_live_{prefix}_{random}"
    checksum = crc32(body.encode("ascii")) & 0xFFFFFFFF
    return f"{body}_{checksum:08x}"


def _assert_orch_worker_begin_stage_response(  # noqa: PLR0915 -- full client contract assertions
    doc: Mapping[str, Any],
    *,
    stage_type: str,
) -> None:
    """Validate ``BeginStageResponse`` by ``orch-worker`` ``loop_runner.rs`` & ``protocol.rs`` rules."""
    from planner.modules.context.public import canonical_json_digest, sha256_text

    outcome = doc.get("outcome")
    assert outcome in {"refused", "already_completed", "ready"}, f"unexpected BeginStage outcome {outcome!r}"
    if outcome != "ready" or doc.get("already_completed"):
        return

    stage_rec_id = doc.get("stage_record_id")
    assert isinstance(stage_rec_id, str)
    assert UUID(stage_rec_id)
    is_agent_stage = stage_type in {"agent_step", "agent_review", "advisor_consult"}
    if not is_agent_stage:
        return

    step = doc.get("step")
    assert isinstance(step, Mapping), "BeginStage ready response for agent stage is missing step payload"
    step_id = step.get("step_id")
    assert isinstance(step_id, str)
    assert UUID(step_id)

    step_ctx = step.get("context")
    assert isinstance(step_ctx, Mapping), "BeginStage step payload is missing pinned Phase-A step.context"
    manifest_id = step_ctx.get("manifest_id")
    assert isinstance(manifest_id, str)
    assert UUID(manifest_id)
    assert step_ctx.get("estimator_id") == "heuristic-v1"
    assert isinstance(step_ctx.get("store_host_content"), bool)

    # HostLimitsV1 has #[serde(deny_unknown_fields)] in orch-context/src/finalize.rs
    host_limits = step_ctx.get("host_limits")
    assert isinstance(host_limits, Mapping)
    assert set(host_limits.keys()) == {"max_bytes", "max_work_paths"}
    assert type(host_limits["max_bytes"]) is int
    assert host_limits["max_bytes"] >= 1
    assert type(host_limits["max_work_paths"]) is int
    assert host_limits["max_work_paths"] >= 1

    # ContextDraft wire structure matching orch-context/src/finalize.rs::ContextDraft & draft_meta_of
    draft = step_ctx.get("draft")
    assert isinstance(draft, Mapping)
    assert draft.get("manifest_id") == manifest_id
    blocks = draft.get("blocks")
    assert isinstance(blocks, list)
    assert len(blocks) >= 1
    valid_trusts = {
        "system",
        "operator",
        "project",
        "repository",
        "model",
        "external",
        "third_party",
        "memory",
    }
    valid_classes = {"core", "task", "supporting", "retrieval"}
    d_meta: list[dict[str, Any]] = []
    for block in blocks:
        assert isinstance(block, Mapping)
        assert isinstance(block.get("ordinal"), int)
        assert block.get("budget_class") in valid_classes
        assert block.get("trust") in valid_trusts
        content = block.get("content")
        assert isinstance(content, str)
        assert content
        assert block.get("content_digest") == sha256_text(content)
        tokens_est = block.get("tokens_estimate")
        assert isinstance(tokens_est, int)
        assert tokens_est >= 1
        d_meta.append(
            {
                "block_ref": f"d:{block['ordinal']}",
                "ordinal": block["ordinal"],
                "block_type": block["block_type"],
                "budget_class": block["budget_class"],
                "mandatory": block["mandatory"],
                "source_kind": block["source_kind"],
                "source_ref": block["source_ref"],
                "source_version": block["source_version"],
                "trust": block["trust"],
                "atomic_group": block["atomic_group"],
                "tokens_estimate": tokens_est,
                "content_digest": block["content_digest"],
                "reason": block["reason"],
            }
        )
    budget = draft.get("budget")
    assert isinstance(budget, Mapping)
    assert budget.get("estimator_id") == "heuristic-v1"
    total_limit = budget.get("total_limit")
    assert isinstance(total_limit, int)
    assert total_limit >= 1
    assert isinstance(budget.get("skills_budget"), int)
    cls_limits = budget.get("class_limits")
    assert isinstance(cls_limits, Mapping)
    expected_draft_meta = {
        "manifest_id": manifest_id,
        "blocks": d_meta,
        "conditional": [],
        "host_inputs": list(draft.get("host_inputs", [])),
        "budget": {
            "total_limit": budget["total_limit"],
            "class_limits": {
                "core": cls_limits.get("core"),
                "retrieval": cls_limits.get("retrieval"),
                "supporting": cls_limits.get("supporting"),
                "task": cls_limits.get("task"),
            },
            "skills_budget": budget["skills_budget"],
            "skills_remaining": int(draft.get("skills_trace", {}).get("skills_remaining", 0)),
            "estimator_id": budget["estimator_id"],
        },
        "repo_max_files": int(draft.get("repo_max_files", 8)),
        "resume": draft.get("resume"),
    }
    assert draft.get("draft_digest") == canonical_json_digest(expected_draft_meta)


def test_r2_b1_stage_mcp_orch_worker_headers_and_notifications() -> None:
    """B1 regression: HTTP Stage MCP accepts orch-worker X-Orch-* headers and JSON notifications."""
    env = _build_env()
    mcp_path = f"/api/v1/worker/assignments/{env.assignment_id}/mcp"
    orch_headers = {
        "X-Orch-Fencing-Token": str(env.fencing_token),
        "X-Orch-Attempt-Id": str(env.attempt_id),
        "X-Orch-Worker-Id": str(env.worker_id),
        "X-Orch-Stage-Record-Id": str(env.stage_record_id),
        "X-Orch-Step-Id": str(env.step_id),
    }

    # Both worker_token and assignment_token work with exact orch-worker wire headers
    for token in (env.worker_token, env.assignment_token):
        init_res = _req(
            env.asgi,
            "POST",
            mcp_path,
            headers=_auth(token, orch_headers),
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        assert init_res.status == 200
        assert init_res.json()["result"]["serverInfo"]["name"] == "planner"

        # Notification MUST return HTTP 200 valid JSON so orch-worker handle_json_response succeeds
        notif_res = _req(
            env.asgi,
            "POST",
            mcp_path,
            headers=_auth(token, orch_headers),
            body={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        )
        assert notif_res.status == 200
        assert notif_res.headers["content-type"].startswith("application/json")
        notif_doc = notif_res.json()
        assert notif_doc == {"jsonrpc": "2.0", "result": {}}

        list_res = _req(
            env.asgi,
            "POST",
            mcp_path,
            headers=_auth(token, orch_headers),
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_res.status == 200
        names = {t["name"] for t in list_res.json()["result"]["tools"]}
        assert {"planner_record_note", "planner_ask_question", "planner_fetch"} <= names

        call_res = _req(
            env.asgi,
            "POST",
            mcp_path,
            headers=_auth(token, orch_headers),
            body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "planner_record_note", "arguments": {"note": "orch-worker note"}},
            },
        )
        assert call_res.status == 200
        assert call_res.json()["result"]["isError"] is False

    # Mismatched X-Orch-Attempt-Id -> 409 LEASE_LOST
    bad_attempt = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, {**orch_headers, "X-Orch-Attempt-Id": str(env.app.ids.new_id())}),
        body={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
    )
    assert bad_attempt.status == 409
    assert bad_attempt.json()["code"] == "LEASE_LOST"

    # Mismatched X-Orch-Worker-Id -> 403 FORBIDDEN
    bad_worker = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, {**orch_headers, "X-Orch-Worker-Id": str(env.app.ids.new_id())}),
        body={"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}},
    )
    assert bad_worker.status == 403
    assert bad_worker.json()["code"] == "FORBIDDEN"

    # Conflicting X-Orch-Fencing-Token vs X-Planner-Fencing-Token -> 422 SCHEMA_INVALID
    conflict_hdr = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(
            env.worker_token, {**orch_headers, "X-Planner-Fencing-Token": str(env.fencing_token + 1)}
        ),
        body={"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {}},
    )
    assert conflict_hdr.status == 422
    assert conflict_hdr.json()["code"] == "SCHEMA_INVALID"

    # Expired lease -> 409 LEASE_LOST even with valid X-Orch-* headers
    env.clock.advance(timedelta(seconds=301))
    expired = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=_auth(env.worker_token, orch_headers),
        body={"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
    )
    assert expired.status == 409
    assert expired.json()["code"] == "LEASE_LOST"


def test_r2_b3_stage_mcp_ask_question_bound_to_assignment_task() -> None:
    """B3 regression: planner_ask_question targets ONLY the assignment's task and rejects foreign refs."""
    env = _build_env()
    p10_id = TaskId(env.app.ids.new_id())
    meta = RequestMeta("seed-b3-two-tasks", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=False) as uow:
        task_repo = uow.repo(RunTaskRepository)
        p11 = task_repo.get(env.task_id)
        # Move assigned P1.1 to position 1 and place READY P1.0 at position 0
        task_repo.save(
            replace(p11, position=1, row_version=p11.row_version + 1), expected_version=p11.row_version
        )
        p10 = replace(
            p11,
            id=p10_id,
            display_key="P1.0",
            position=0,
            status=TaskStatus.READY,
            current_attempt_id=None,
            attempt_count=0,
            fencing_epoch=0,
            row_version=1,
        )
        task_repo.add_many((p10,), ())
        uow.commit()

    mcp_path = f"/api/v1/worker/assignments/{env.assignment_id}/mcp"
    headers = _auth(
        env.worker_token,
        {
            "X-Orch-Fencing-Token": str(env.fencing_token),
            "X-Orch-Attempt-Id": str(env.attempt_id),
            "X-Orch-Worker-Id": str(env.worker_id),
            "X-Orch-Stage-Record-Id": str(env.stage_record_id),
        },
    )

    # 1. Mismatched explicit task_id (P1.0) MUST be rejected with ZERO mutations
    wrong_task = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=headers,
        body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "planner_ask_question",
                "arguments": {"task_id": str(p10_id), "prompt": "Should fail"},
            },
        },
    )
    assert wrong_task.status == 200
    assert wrong_task.json()["result"]["isError"] is True
    err_doc = json.loads(wrong_task.json()["result"]["content"][0]["text"])
    assert err_doc["error"]["code"] == "FORBIDDEN"

    # Mismatched explicit run_id MUST also be rejected with ZERO mutations
    wrong_run = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=headers,
        body={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "planner_ask_question",
                "arguments": {"run_id": str(env.app.ids.new_id()), "prompt": "Wrong run"},
            },
        },
    )
    assert wrong_run.status == 200
    assert wrong_run.json()["result"]["isError"] is True

    with env.app.uow_factory(meta, readonly=True) as uow:
        assert uow.repo(RunTaskRepository).get(p10_id).status is TaskStatus.READY
        assert uow.repo(RunTaskRepository).get(env.task_id).status is TaskStatus.EXECUTING
        assert len(uow.repo(InboxRepository).list_open_for_run(env.run_id)) == 0

    # 2. Valid call with ONLY prompt binds automatically to assigned task P1.1 (NOT P1.0!)
    ok_q = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=headers,
        body={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "planner_ask_question", "arguments": {"prompt": "Approve migration?"}},
        },
    )
    assert ok_q.status == 200
    res = ok_q.json()["result"]
    assert res["isError"] is False
    parsed = json.loads(res["content"][0]["text"])
    assert parsed["task_id"] == str(env.task_id)
    assert parsed["run_id"] == str(env.run_id)

    with env.app.uow_factory(meta, readonly=True) as uow:
        assert uow.repo(RunTaskRepository).get(p10_id).status is TaskStatus.READY
        assert uow.repo(RunTaskRepository).get(env.task_id).status is TaskStatus.AWAITING_DECISION
        open_reqs = uow.repo(InboxRepository).list_open_for_run(env.run_id)
        assert len(open_reqs) == 1
        assert open_reqs[0].task_id == env.task_id


def test_r2_b2_m2_m3_m4_worker_protocol_idempotency_empty_queue_and_release(  # noqa: PLR0915 -- full worker E2E
    monkeypatch: Any,
) -> None:
    """B2/M2/M3/M4 regression: orch-worker DTOs, empty queue, idempotency, renew->begin->result, release."""
    _ensure_orch_native(monkeypatch)
    env = _build_env()

    claim_dto = {
        "worker_id": str(env.worker_id),
        "host_id": str(env.host_id),
        "workspace_id": str(env.workspace_id),
        "offer": {
            "capabilities": [],
            "labels": [],
            "environment_kinds": [],
            "isolation_profiles": [],
        },
    }

    # M2: Empty queue (only P1.1 exists and is executing) -> HTTP 200 NothingToClaim (NOT 500!)
    empty_res = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8800"}),
        body=claim_dto,
    )
    assert empty_res.status == 200
    assert empty_res.json() == {"outcome": "nothing_to_claim"}

    # Seed two READY tasks (P1.2 and P1.3) and increase max_units to 4
    p12_id = TaskId(env.app.ids.new_id())
    p13_id = TaskId(env.app.ids.new_id())
    meta = RequestMeta("seed-worker-tasks", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=False) as uow:
        run_repo = uow.repo(RunRepository)
        run = run_repo.get(env.run_id)
        run_repo.save(
            replace(run, max_units=4, row_version=run.row_version + 1),
            expected_version=run.row_version,
        )
        task_repo = uow.repo(RunTaskRepository)
        base_task = task_repo.get(env.task_id)
        t12 = replace(
            base_task,
            id=p12_id,
            display_key="P1.2",
            position=2,
            status=TaskStatus.READY,
            current_attempt_id=None,
            attempt_count=0,
            fencing_epoch=0,
            declared_write_scope=(),
            row_version=1,
        )
        t13 = replace(t12, id=p13_id, display_key="P1.3", position=3)
        task_repo.add_many((t12, t13), ())
        uow.commit()

    # M3 + B2: Repeated claim with identical Idempotency-Key returns SAME assignment and claims ONLY one task
    idem_key = "129f58d0-d040-485b-88cc-445cd75e8801"
    claim_1 = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": idem_key}),
        body=claim_dto,
    )
    assert claim_1.status == 200
    claimed = claim_1.json()
    assert claimed["task_id"] == str(p12_id)
    assert claimed["lease_ttl_seconds"] == 300
    assert claimed["renew_every_seconds"] >= 1
    assert claimed["instruction"]["kind"] == "run_stage"
    assert claimed["instruction"]["stage_id"] == "prepare"
    assert claimed["instruction"]["stage_type"] == "prepare_environment"
    assert claimed["instruction"]["round_no"] == 1
    assert claimed["instruction"]["input_digest"]
    assert claimed["task"]["display_key"] == "P1.2"
    assert claimed["reaped"] == []

    claim_2 = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": idem_key}),
        body=claim_dto,
    )
    assert claim_2.status == 200
    assert claim_2.headers.get("idempotency-replayed") == "true"
    assert claim_2.json() == claimed

    # P1.3 must remain READY (not claimed by the retry!)
    with env.app.uow_factory(meta, readonly=True) as uow:
        assert uow.repo(RunTaskRepository).get(p13_id).status is TaskStatus.READY

    # Reusing the same Idempotency-Key with a different payload -> 409 IDEMPOTENCY_KEY_REUSED
    reused_diff = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": idem_key}),
        body={**claim_dto, "lease_ttl_seconds": 600},
    )
    assert reused_diff.status == 409
    assert reused_diff.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    # Assignment token still gets 403 on claim
    assign_claim = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.assignment_token),
        body=claim_dto,
    )
    assert assign_claim.status == 403

    # B2: RenewLeaseRequest with nested claim -> 200 RenewLeaseResponse
    worker_claim = {
        "assignment_id": claimed["assignment_id"],
        "attempt_id": claimed["attempt_id"],
        "worker_id": str(env.worker_id),
        "fencing_token": claimed["fencing_token"],
    }
    renew_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/heartbeat",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8802"}),
        body={"claim": worker_claim, "progress": {"phase": "prepare"}},
    )
    assert renew_res.status == 200
    renew_doc = renew_res.json()
    assert renew_doc["lease_expires_at"]
    assert renew_doc["cancel_requested"] is False
    assert renew_doc["snapshot_requested"] is False

    # B2: BeginStageRequest with nested claim (no stage_type, after renew!) -> 201 BeginStageResponse
    begin_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8803"}),
        body={
            "claim": worker_claim,
            "stage_id": claimed["instruction"]["stage_id"],
            "round_no": claimed["instruction"]["round_no"],
            "input_digest": claimed["instruction"]["input_digest"],
        },
    )
    assert begin_res.status == 201
    begin_doc = begin_res.json()
    _assert_orch_worker_begin_stage_response(begin_doc, stage_type="prepare_environment")
    assert begin_doc["outcome"] == "ready"
    assert begin_doc["already_completed"] is False
    assert "step" not in begin_doc
    stage_rec_id = begin_doc["stage_record_id"]

    # B2: RecordStageResultRequest with nested claim + outcome/outcome_kind -> 200 RecordStageResultResponse
    result_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages/{stage_rec_id}/result",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8804"}),
        body={
            "claim": worker_claim,
            "stage_record_id": stage_rec_id,
            "outcome_kind": "success",
            "outcome": {"prepared": True},
            "evidence": [],
        },
    )
    assert result_res.status == 200
    result_doc = result_res.json()
    assert result_doc["task_status"] == "executing"
    assert result_doc["next"]["kind"] == "run_stage"
    assert result_doc["next"]["stage_id"] == "implement"
    assert result_doc["next"]["stage_type"] == "agent_step"

    # B2 (already_completed): Re-calling BeginStage for completed prepare with a new key -> already_completed
    dup_prepare = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8810"}),
        body={
            "claim": worker_claim,
            "stage_id": "prepare",
            "round_no": 1,
            "input_digest": claimed["instruction"]["input_digest"],
        },
    )
    assert dup_prepare.status == 200
    dup_prepare_doc = dup_prepare.json()
    _assert_orch_worker_begin_stage_response(dup_prepare_doc, stage_type="prepare_environment")
    assert dup_prepare_doc["outcome"] == "already_completed"
    assert dup_prepare_doc["already_completed"] is True
    assert dup_prepare_doc["stage_record_id"] == stage_rec_id
    assert dup_prepare_doc["prior_outcome"] == {"prepared": True}
    assert dup_prepare_doc["prior_outcome_kind"] == "success"
    assert dup_prepare_doc["next"]["stage_id"] == "implement"

    # B2 (agent_step fail-closed): Missing or malformed runtime_token_secret is rejected before stage creation
    next_inst = result_doc["next"]
    missing_secret_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8811"}),
        body={
            "claim": worker_claim,
            "stage_id": next_inst["stage_id"],
            "round_no": next_inst["round_no"],
            "input_digest": next_inst["input_digest"],
        },
    )
    assert missing_secret_res.status == 403
    assert missing_secret_res.json()["code"] == "FORBIDDEN"

    bad_secret_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8812"}),
        body={
            "claim": worker_claim,
            "stage_id": next_inst["stage_id"],
            "round_no": next_inst["round_no"],
            "input_digest": next_inst["input_digest"],
            "runtime_token_secret": "not-a-valid-secret",
        },
    )
    assert bad_secret_res.status == 422
    assert bad_secret_res.json()["code"] == "SCHEMA_INVALID"

    # B2 (agent_step): Begin implement with orch-worker runtime_token_secret -> ready + BeginStageStep
    agent_runtime_secret = _make_orch_worker_runtime_secret(77)
    impl_idem_key = "129f58d0-d040-485b-88cc-445cd75e8813"
    impl_body = {
        "claim": worker_claim,
        "stage_id": next_inst["stage_id"],
        "round_no": next_inst["round_no"],
        "input_digest": next_inst["input_digest"],
        "runtime_token_secret": agent_runtime_secret,
    }
    begin_impl = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": impl_idem_key}),
        body=impl_body,
    )
    assert begin_impl.status == 201
    impl_doc = begin_impl.json()
    _assert_orch_worker_begin_stage_response(impl_doc, stage_type="agent_step")
    assert impl_doc["outcome"] == "ready"
    assert impl_doc["already_completed"] is False
    impl_step = impl_doc["step"]
    assert impl_step["role"] == "executor"
    impl_step_id = impl_step["step_id"]
    impl_manifest_id = impl_step["context"]["manifest_id"]

    # Verify Phase-A context manifest is persisted, fenced, and accepted by Phase-C finalize endpoint
    from planner.kernel.ids import ContextManifestId
    from planner.modules.context.public import canonical_json_digest as ctx_canonical_digest
    from planner.modules.context.public import get_context_manifest, sha256_text

    with env.app.uow_factory(meta, readonly=True) as uow:
        stored_manifest = get_context_manifest(uow, ContextManifestId(UUID(impl_manifest_id)))
        assert stored_manifest.workspace_id == env.workspace_id
        assert stored_manifest.project_id == env.project_id
        assert stored_manifest.run_id == env.run_id
        assert stored_manifest.task_id == p12_id
        assert stored_manifest.attempt_id == AttemptId(UUID(claimed["attempt_id"]))
        assert stored_manifest.draft_digest == impl_step["context"]["draft"]["draft_digest"]

    impl_draft = impl_step["context"]["draft"]
    impl_blocks = impl_draft["blocks"]
    core_tokens = sum(int(b["tokens_estimate"]) for b in impl_blocks if b["budget_class"] == "core")
    task_tokens = sum(int(b["tokens_estimate"]) for b in impl_blocks if b["budget_class"] == "task")
    prompt_text = "rendered implement prompt"
    prompt_bytes = prompt_text.encode("utf-8")
    impl_prompt_digest = sha256_text(prompt_text)

    # B2 (R4): orch-worker uploads rendered prompt via POST /api/v1/workspaces/{workspace_id}/blobs
    # before calling finalize-manifest with prompt_staged_blob (and prompt_file_version_id omitted).
    blob_url = f"/api/v1/workspaces/{env.workspace_id}/blobs"
    blob_query = "media_type=text%2Fmarkdown%3B+charset%3Dutf-8"
    blob_idem_key = "129f58d0-d040-485b-88cc-445cd75e8820"

    # Binary BodyPolicy rejects JSON body on blob upload (415) and missing Content-Length (411)
    blob_wrong_ct = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=_auth(
            env.worker_token,
            {
                "Content-Type": "application/json",
                "Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8821",
            },
        ),
        body=prompt_bytes,
    )
    assert blob_wrong_ct.status == 415
    assert blob_wrong_ct.json()["code"] == "UNSUPPORTED_MEDIA_TYPE"

    blob_no_len = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=_auth(
            env.worker_token,
            {
                "Content-Type": "application/octet-stream",
                "Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8822",
            },
        ),
        body=b"",
    )
    assert blob_no_len.status == 411
    assert blob_no_len.json()["code"] == "LENGTH_REQUIRED"

    # Step-scoped assignment token lacks file.write -> 403 on workspace blob upload
    blob_assign_denied = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=_auth(
            agent_runtime_secret,
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(prompt_bytes)),
                "Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8823",
                "SKM-Expected-Digest": impl_prompt_digest,
            },
        ),
        body=prompt_bytes,
    )
    assert blob_assign_denied.status == 403
    assert blob_assign_denied.json()["code"] == "FORBIDDEN"

    # Expected digest mismatch -> 422 BLOB_DIGEST_MISMATCH
    blob_bad_digest = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=_auth(
            env.worker_token,
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(prompt_bytes)),
                "Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8824",
                "SKM-Expected-Digest": "sha256:" + ("0" * 64),
            },
        ),
        body=prompt_bytes,
    )
    assert blob_bad_digest.status == 422
    assert blob_bad_digest.json()["code"] == "BLOB_DIGEST_MISMATCH"

    # Valid orch-worker upload_blob -> 201 StagedBlobRef matching digest & size
    upload_headers = _auth(
        env.worker_token,
        {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(prompt_bytes)),
            "Idempotency-Key": blob_idem_key,
            "SKM-Expected-Digest": impl_prompt_digest,
        },
    )
    blob_res = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=upload_headers,
        body=prompt_bytes,
    )
    assert blob_res.status == 201
    prompt_blob_ref = blob_res.json()
    assert set(prompt_blob_ref.keys()) == {"staged_blob_id", "workspace_id", "digest", "size", "media_type"}
    UUID(prompt_blob_ref["staged_blob_id"])
    assert prompt_blob_ref["workspace_id"] == str(env.workspace_id)
    assert prompt_blob_ref["digest"] == impl_prompt_digest
    assert prompt_blob_ref["size"] == len(prompt_bytes)
    assert prompt_blob_ref["media_type"] == "text/markdown"

    # Idempotency replay on upload_blob returns identical StagedBlobRef; payload change -> 409
    blob_replay = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=upload_headers,
        body=prompt_bytes,
    )
    assert blob_replay.status == 201
    assert blob_replay.json() == prompt_blob_ref

    other_prompt_bytes = b"different prompt payload"
    blob_reuse_diff = _req(
        env.asgi,
        "POST",
        blob_url,
        query=blob_query,
        headers=_auth(
            env.worker_token,
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(other_prompt_bytes)),
                "Idempotency-Key": blob_idem_key,
                "SKM-Expected-Digest": sha256_text(other_prompt_bytes.decode("utf-8")),
            },
        ),
        body=other_prompt_bytes,
    )
    assert blob_reuse_diff.status == 409
    assert blob_reuse_diff.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    impl_selection = {
        "included": [[f"d:{b['ordinal']}", idx] for idx, b in enumerate(impl_blocks)],
        "excluded": [],
        "class_usage": {"core": core_tokens, "task": task_tokens, "supporting": 0, "retrieval": 0},
        "total_tokens": core_tokens + task_tokens,
        "task_digest": ctx_canonical_digest(
            [[b["block_type"], b["source_ref"], b["content_digest"]] for b in impl_blocks]
        ),
        "mode": "full",
    }
    impl_finalize = _req(
        env.asgi,
        "POST",
        f"/api/v1/context-manifests/{impl_manifest_id}/finalize",
        headers=_auth(env.worker_token),
        body={
            "claim": worker_claim,
            "manifest_id": impl_manifest_id,
            "draft_digest": impl_draft["draft_digest"],
            "host_blocks": [],
            "host_facts": {
                "deps": [],
                "work_paths_count": 0,
                "work_paths_truncated": False,
                "work_paths": [],
            },
            "selection": impl_selection,
            "rendered_prompt_digest": impl_prompt_digest,
            "estimator_id": impl_step["context"]["estimator_id"],
            "runtime_self_loaded": [],
            "prompt_staged_blob": prompt_blob_ref,
        },
    )
    assert impl_finalize.status == 200
    impl_fin_doc = impl_finalize.json()
    assert impl_fin_doc["manifest_id"] == impl_manifest_id
    assert impl_fin_doc["state"] == "final"
    assert impl_fin_doc["prompt_digest"] == impl_prompt_digest
    assert impl_fin_doc["total_tokens_estimate"] == core_tokens + task_tokens

    # Verify staged blob was consumed and registered as a real FileVersion on the finalized manifest
    from planner.modules.artifacts.public import get_file_version

    with env.app.uow_factory(meta, readonly=True) as uow:
        finalized_manifest = get_context_manifest(uow, ContextManifestId(UUID(impl_manifest_id)))
        assert finalized_manifest.prompt_file_version_id is not None
        assert str(finalized_manifest.prompt_file_version_id) != prompt_blob_ref["staged_blob_id"]
        fv = get_file_version(uow, finalized_manifest.prompt_file_version_id)
        assert fv.digest == impl_prompt_digest
        assert fv.size_bytes == len(prompt_bytes)

    # Replay on BeginStage agent_step returns exact same step/manifest; diff body -> 409
    begin_impl_replay = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": impl_idem_key}),
        body=impl_body,
    )
    assert begin_impl_replay.status == 201
    assert begin_impl_replay.headers.get("idempotency-replayed") == "true"
    assert begin_impl_replay.json() == impl_doc

    begin_impl_reuse_diff = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": impl_idem_key}),
        body={**impl_body, "round_no": 2},
    )
    assert begin_impl_reuse_diff.status == 409
    assert begin_impl_reuse_diff.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    # Phase-B -> runtime_started handoff (per orch-worker loop_runner.rs:1915-1935) before Stage MCP
    runtime_started_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/heartbeat",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8825"}),
        body={
            "claim": worker_claim,
            "progress": {
                "stage_record_id": impl_doc["stage_record_id"],
                "step_id": impl_step_id,
                "phase": "runtime_started",
                "tool_calls": [],
            },
        },
    )
    assert runtime_started_res.status == 200
    rt_doc = runtime_started_res.json()
    assert rt_doc["cancel_requested"] is False
    assert rt_doc["refusal"] is None

    # Step-scoped orch-worker runtime_token_secret authenticates on Stage MCP with matching X-Orch-Step-Id,
    # fails 403 on mismatched step_id, and fails 403 on worker claim
    p12_mcp_headers = {
        "X-Orch-Fencing-Token": str(claimed["fencing_token"]),
        "X-Orch-Attempt-Id": claimed["attempt_id"],
        "X-Orch-Worker-Id": str(env.worker_id),
        "X-Orch-Stage-Record-Id": impl_doc["stage_record_id"],
        "X-Orch-Step-Id": impl_step_id,
    }
    p12_mcp_init = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/mcp",
        headers=_auth(agent_runtime_secret, p12_mcp_headers),
        body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    )
    assert p12_mcp_init.status == 200
    assert "result" in p12_mcp_init.json()

    p12_mcp_wrong_step = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/mcp",
        headers=_auth(agent_runtime_secret, {**p12_mcp_headers, "X-Orch-Step-Id": str(env.app.ids.new_id())}),
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert p12_mcp_wrong_step.status == 403

    p12_secret_claim = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(agent_runtime_secret),
        body=claim_dto,
    )
    assert p12_secret_claim.status == 403

    # M4 (case 1): Claim P1.3, then release BEFORE starting a stage -> task returns to READY with new epoch
    claim_p13 = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8805"}),
        body=claim_dto,
    )
    assert claim_p13.status == 200
    p13_claimed = claim_p13.json()
    assert p13_claimed["task_id"] == str(p13_id)
    p13_first_epoch = int(p13_claimed["fencing_token"])

    rel_p13 = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{p13_claimed['assignment_id']}/release",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8806"}),
        body={
            "claim": {
                "assignment_id": p13_claimed["assignment_id"],
                "attempt_id": p13_claimed["attempt_id"],
                "worker_id": str(env.worker_id),
                "fencing_token": p13_first_epoch,
            },
            "reason": "worker_shutdown",
            "retain_environment": True,
        },
    )
    assert rel_p13.status == 200
    assert rel_p13.json()["state"] == "released"
    assert rel_p13.json()["task_status"] == "ready"

    with env.app.uow_factory(meta, readonly=True) as uow:
        t13_after = uow.repo(RunTaskRepository).get(p13_id)
        att13_after = uow.repo(AttemptRepository).get(AttemptId(UUID(p13_claimed["attempt_id"])))
        assert t13_after.status is TaskStatus.READY
        assert t13_after.current_attempt_id is None
        assert t13_after.fencing_epoch > p13_first_epoch
        assert att13_after.state is AttemptState.CANCELLED

    # Re-claiming P1.3 succeeds with strictly higher fencing epoch
    reclaim_p13 = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8807"}),
        body=claim_dto,
    )
    assert reclaim_p13.status == 200
    assert reclaim_p13.json()["task_id"] == str(p13_id)
    assert int(reclaim_p13.json()["fencing_token"]) > p13_first_epoch + 1

    # M4 (case 2): Releasing while a stage is actively RUNNING (env.assignment_id) is rejected BEFORE commit
    rel_running = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{env.assignment_id}/release",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e8808"}),
        body={
            "claim": {
                "assignment_id": str(env.assignment_id),
                "attempt_id": str(env.attempt_id),
                "worker_id": str(env.worker_id),
                "fencing_token": env.fencing_token,
            },
            "reason": "premature",
            "retain_environment": False,
        },
    )
    assert rel_running.status == 409
    assert rel_running.json()["code"] == "INVALID_TRANSITION"

    # Because release was rejected before commit, assignment remains ACTIVE and expire_leases reclaims it
    env.clock.advance(timedelta(seconds=301))
    with env.app.uow_factory(meta, readonly=False) as uow:
        expired_count = expire_leases(uow, now=env.clock.now())
        uow.commit()
    assert expired_count >= 1
    with env.app.uow_factory(meta, readonly=True) as uow:
        assert uow.repo(AssignmentRepository).get(env.assignment_id).state is AssignmentState.EXPIRED
        # A planned writer was interrupted mid-stage. Preserve evidence and require reconciliation.
        interrupted = uow.repo(RunTaskRepository).get(env.task_id)
        assert interrupted.status is TaskStatus.BLOCKED
        assert interrupted.current_attempt_id == env.attempt_id
        assert uow.repo(AttemptRepository).get(env.attempt_id).state is AttemptState.TIMED_OUT

    # Finalize-manifest rejects Idempotency-Key (per orch-worker IdempotencyPolicy::Forbidden)
    fin_idem = _req(
        env.asgi,
        "POST",
        f"/api/v1/context-manifests/{env.app.ids.new_id()}/finalize",
        headers=_auth(env.worker_token, {"Idempotency-Key": "forbidden-key-1"}),
        body={},
    )
    assert fin_idem.status == 422
    assert fin_idem.json()["code"] == "SCHEMA_INVALID"


def test_r2_m1_project_hooks_evaluate_endpoint_contract() -> None:
    """M1 regression: POST /api/v1/projects/{project_id}/hooks/evaluate matches orch-local response."""
    env = _build_env()
    url = f"/api/v1/projects/{env.project_id}/hooks/evaluate"
    allowed_response_keys = {"decision", "policy_context", "mode"}
    required_decision_keys = {
        "schema_version",
        "surface",
        "mode",
        "verdict",
        "reason_code",
        "user_message",
        "agent_message",
        "additional_context",
    }

    def _assert_valid_planner_hook_response(doc: dict[str, Any], expected_surface: str) -> None:
        assert set(doc.keys()) <= allowed_response_keys
        assert doc.get("decision") is not None or doc.get("policy_context") is not None
        dec = doc.get("decision")
        if dec is not None:
            assert set(dec.keys()) == required_decision_keys
            assert dec["schema_version"] == "v1"
            assert dec["surface"] == expected_surface
            assert dec["mode"] in {"off", "warn", "strict"}
            assert dec["verdict"] in {"none", "allow", "warn", "ask", "deny", "context"}

    # 1. lifecycle.plan_guard -> Deny on .skm/plan.json (MANAGED_FILE)
    pg_managed = _req(
        env.asgi,
        "POST",
        url,
        headers=_auth(env.owner_token),
        body={
            "schema_version": "v1",
            "project_id": str(env.project_id),
            "target": "claude_code",
            "surface": "lifecycle.plan_guard",
            "event": {
                "target": "claude_code",
                "kind": "pre_tool",
                "session_id": None,
                "cwd": "/repo",
                "tool_name": "Write",
                "command": None,
                "paths": ["/repo/.skm/plan.json"],
                "prompt": None,
                "stop_status": None,
                "raw_event_name": "PreToolUse",
            },
        },
    )
    assert pg_managed.status == 200
    pg_doc = pg_managed.json()
    _assert_valid_planner_hook_response(pg_doc, "lifecycle.plan_guard")
    assert pg_doc["decision"]["verdict"] == "deny"
    assert pg_doc["decision"]["reason_code"] == "MANAGED_FILE"

    # 2. lifecycle.plan_guard -> Deny on active task write scope (PLAN_STAGE_BYPASS)
    pg_scope = _req(
        env.asgi,
        "POST",
        url,
        headers=_auth(env.owner_token),
        body={
            "schema_version": "v1",
            "project_id": str(env.project_id),
            "target": "codex",
            "surface": "lifecycle.plan_guard",
            "event": {
                "target": "codex",
                "kind": "pre_tool",
                "session_id": None,
                "cwd": "/repo",
                "tool_name": "Edit",
                "command": None,
                "paths": [],
                "prompt": None,
                "stop_status": None,
                "raw_event_name": "PreToolUse",
                "file_operations": [{"action": "edit", "path": "/repo/src/protected/a.py"}],
            },
        },
    )
    assert pg_scope.status == 200
    pg_scope_doc = pg_scope.json()
    _assert_valid_planner_hook_response(pg_scope_doc, "lifecycle.plan_guard")
    assert pg_scope_doc["decision"]["verdict"] == "deny"
    assert pg_scope_doc["decision"]["reason_code"] == "PLAN_STAGE_BYPASS"

    # 3. lifecycle.review_gate -> Deny when active run requires review without fresh green receipt
    rg = _req(
        env.asgi,
        "POST",
        url,
        headers=_auth(env.owner_token),
        body={
            "schema_version": "v1",
            "project_id": str(env.project_id),
            "target": "claude_code",
            "surface": "lifecycle.review_gate",
            "event": {
                "target": "claude_code",
                "kind": "stop",
                "session_id": None,
                "cwd": "/repo",
                "tool_name": None,
                "command": None,
                "paths": [],
                "prompt": None,
                "stop_status": None,
                "raw_event_name": "Stop",
            },
        },
    )
    assert rg.status == 200
    rg_doc = rg.json()
    _assert_valid_planner_hook_response(rg_doc, "lifecycle.review_gate")
    assert rg_doc["decision"]["verdict"] == "deny"
    assert rg_doc["policy_context"] == {"review_fresh": False, "open_blockers": False}

    # 4. context.session_start -> Context with non-empty session_context fact
    sc = _req(
        env.asgi,
        "POST",
        url,
        headers=_auth(env.owner_token),
        body={
            "schema_version": "v1",
            "project_id": str(env.project_id),
            "target": "claude_code",
            "surface": "context.session_start",
            "event": {
                "target": "claude_code",
                "kind": "session_start",
                "session_id": None,
                "cwd": "/repo",
                "tool_name": None,
                "command": None,
                "paths": [],
                "prompt": None,
                "stop_status": None,
                "raw_event_name": "SessionStart",
            },
        },
    )
    assert sc.status == 200
    sc_doc = sc.json()
    _assert_valid_planner_hook_response(sc_doc, "context.session_start")
    assert sc_doc["decision"]["verdict"] == "context"
    assert "demo-proj" in sc_doc["policy_context"]["session_context"]


def test_r2_m8_http_stage_mcp_continuation_fetch_preserves_snapshot() -> None:
    """M8 regression: HTTP Stage MCP persists continuation receipts without re-executing tools."""
    env = _build_env()
    meta = RequestMeta("seed-400-tasks", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=False) as uow:
        task_repo = uow.repo(RunTaskRepository)
        base = task_repo.get(env.task_id)
        extras = [
            replace(
                base,
                id=TaskId(env.app.ids.new_id()),
                display_key=f"P1.{idx}",
                position=idx,
                status=TaskStatus.READY,
                current_attempt_id=None,
                attempt_count=0,
                fencing_epoch=0,
                row_version=1,
            )
            for idx in range(2, 402)
        ]
        task_repo.add_many(extras, ())
        uow.commit()

    mcp_path = f"/api/v1/worker/assignments/{env.assignment_id}/mcp"
    headers = _auth(
        env.worker_token,
        {
            "X-Orch-Fencing-Token": str(env.fencing_token),
            "X-Orch-Attempt-Id": str(env.attempt_id),
            "X-Orch-Worker-Id": str(env.worker_id),
            "X-Orch-Stage-Record-Id": str(env.stage_record_id),
        },
    )

    # planner_fetch must be published in tools/list
    tools_res = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=headers,
        body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert tools_res.status == 200
    assert any(t["name"] == "planner_fetch" for t in tools_res.json()["result"]["tools"])

    # Oversized planner_task_list returns truncated response + next_receipt
    first = _req(
        env.asgi,
        "POST",
        mcp_path,
        headers=headers,
        body={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "planner_task_list", "arguments": {}},
        },
    )
    assert first.status == 200
    page = json.loads(first.json()["result"]["content"][0]["text"])
    assert page["truncated"] is True
    assert page["total_chars"] > 40_000
    assert page["next_receipt"]

    # Mutate task list mid-pagination to prove planner_fetch serves immutable snapshot without re-running
    with env.app.uow_factory(meta, readonly=False) as uow:
        task_repo = uow.repo(RunTaskRepository)
        base = task_repo.get(env.task_id)
        task_repo.add_many(
            (
                replace(
                    base,
                    id=TaskId(env.app.ids.new_id()),
                    display_key="P1.999",
                    position=999,
                    status=TaskStatus.READY,
                    current_attempt_id=None,
                    attempt_count=0,
                    fencing_epoch=0,
                    row_version=1,
                ),
            ),
            (),
        )
        uow.commit()

    chunks = [page["chunk"]]
    next_receipt = page["next_receipt"]
    req_id = 3
    while next_receipt is not None:
        cont = _req(
            env.asgi,
            "POST",
            mcp_path,
            headers=headers,
            body={
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": "planner_fetch", "arguments": {"receipt": next_receipt}},
            },
        )
        assert cont.status == 200
        res = cont.json()["result"]
        assert res["isError"] is False
        page = json.loads(res["content"][0]["text"])
        chunks.append(page["chunk"])
        next_receipt = page["next_receipt"]
        req_id += 1

    assembled = json.loads("".join(chunks))
    assert assembled["run_id"] == str(env.run_id)
    assert len(assembled["items"]) == 401
    assert all(item["display_key"] != "P1.999" for item in assembled["items"])


def test_r2_m9_project_sse_initial_cursor_and_filtered_advancement() -> None:
    """M9 regression: project SSE emits initial cursor frame and advances cursor when filtering."""
    env = _build_env()
    stream_path = f"/api/v1/projects/{env.project_id}/events/stream"

    # 1. Open project stream WITHOUT after and disconnect before any event -> MUST emit initial id + cursor
    initial = _req(env.asgi, "GET", stream_path, headers=_auth(env.owner_token))
    assert initial.status == 200
    init_frames = _parse_sse_frames(initial.text)
    cursor_frames = [f for f in init_frames if f.get("event") == "cursor" and "id" in f]
    assert len(cursor_frames) >= 1
    initial_cursor = int(cursor_frames[-1]["id"])

    # 2. While disconnected, create a plan in this project
    created = _req(
        env.asgi,
        "POST",
        "/api/v1/plans",
        headers=_auth(env.owner_token, {"Idempotency-Key": "idem-m9-project-plan-1"}),
        body={"project_id": str(env.project_id), "title": "Missed While Disconnected"},
    )
    assert created.status == 201

    # 3. Reconnect with Last-Event-ID = initial_cursor -> MUST receive exactly the missed PlanCreated
    reconnected = _req(
        env.asgi,
        "GET",
        stream_path,
        headers=_auth(env.owner_token, {"Last-Event-ID": str(initial_cursor)}),
        query="snapshot=true",
    )
    assert reconnected.status == 200
    ev_frames = [f for f in _parse_sse_frames(reconnected.text) if "event" in f and f["event"] != "cursor"]
    assert len(ev_frames) == 1
    assert ev_frames[0]["event"] == "PlanCreated"
    missed_seq = int(ev_frames[0]["id"])
    assert missed_seq > initial_cursor

    # 4. Filtered project stream (types=NoSuchEvent) MUST emit cursor advancement past missed_seq
    filtered = _req(
        env.asgi,
        "GET",
        stream_path,
        headers=_auth(env.owner_token),
        query=f"after={initial_cursor}&types=NoSuchEvent&snapshot=true",
    )
    assert filtered.status == 200
    filt_cursors = [f for f in _parse_sse_frames(filtered.text) if f.get("event") == "cursor"]
    assert any(int(f["id"]) >= missed_seq for f in filt_cursors)


def test_r2_m5_m6_m7_n1_openapi_codegen_events_and_405_problem() -> None:
    """M5/M6/M7/N1 regression: unique operationIds, DTO codegen/OpenAPI, real event schemas, 405 problem."""
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from tools import gen
    from tools.codegen import load_schema_bundle

    from planner.entrypoints.api.openapi import build_openapi_document
    from planner.entrypoints.api.routes.core import CORE_ROUTES

    env = _build_env()

    # N1: HTTP 405 Method Not Allowed MUST have status=405 inside problem+json body AND Allow header
    mna = _req(
        env.asgi,
        "DELETE",
        "/api/v1/plans",
        headers=_auth(env.owner_token),
        body={},
    )
    assert mna.status == 405
    assert "allow" in mna.headers
    assert mna.headers["content-type"].startswith("application/problem+json")
    assert mna.json()["status"] == 405

    # M5: Every operationId in OpenAPI is globally unique and both draft routes appear in PLANNER_API_ROUTES
    openapi_doc: dict[str, Any] = cast("dict[str, Any]", build_openapi_document())
    op_ids: list[str] = []
    for path_item in openapi_doc["paths"].values():
        for method, op in path_item.items():
            if method in {"get", "post", "put", "patch", "delete"}:
                op_ids.append(str(op["operationId"]))
    assert len(op_ids) == len(set(op_ids))
    assert "planning_replace_draft" in op_ids
    assert "planning_patch_draft" in op_ids

    ts_outputs = gen.outputs(repo_root, only="typescript")
    openapi_ts = next(v for k, v in ts_outputs.items() if k.name == "openapi.ts")
    contracts_ts = next(v for k, v in ts_outputs.items() if k.name == "contracts.ts")
    assert '"planning_replace_draft":' in openapi_ts
    assert '"planning_patch_draft":' in openapi_ts

    # M6: All 54 CORE_ROUTES DTOs & results are covered in bundle, Python/TS codegen, and OpenAPI components
    bundle = load_schema_bundle(repo_root)
    route_urns = {str(m.SCHEMA_URN) for r in CORE_ROUTES for m in (r.dto_type, r.result_type)}
    assert route_urns <= set(bundle.documents.keys())

    py_src = next(iter(gen.outputs(repo_root, only="python").values()))
    ns: dict[str, Any] = {}
    exec(compile(py_src, "contracts_generated.py", "exec"), ns)  # noqa: S102
    assert "CreatePlan" in ns
    assert "CreatePlanResult" in ns
    assert "SaveDraft" in ns
    assert "export interface CreatePlan " in contracts_ts
    assert "export interface CreatePlanResult " in contracts_ts
    assert "export interface SaveDraft " in contracts_ts

    # OpenAPI POST /api/v1/plans declares required Idempotency-Key and real request/response $refs
    create_plan_op = openapi_doc["paths"]["/api/v1/plans"]["post"]
    idem_params = [p for p in create_plan_op["parameters"] if p["name"] == "Idempotency-Key"]
    assert len(idem_params) == 1
    assert idem_params[0]["in"] == "header"
    assert idem_params[0]["required"] is True
    assert create_plan_op["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/CreatePlanRequest"
    }
    assert create_plan_op["responses"]["201"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/CreatePlanResult"
    }
    cp_schema = openapi_doc["components"]["schemas"]["CreatePlanRequest"]
    assert set(cp_schema["required"]) == {"project_id", "title"}

    # Request constructed strictly from OpenAPI spec succeeds with HTTP 201
    spec_req = _req(
        env.asgi,
        "POST",
        "/api/v1/plans",
        headers=_auth(env.owner_token, {"Idempotency-Key": "idem-from-openapi-spec"}),
        body={"project_id": str(env.project_id), "title": "Spec Driven Plan"},
    )
    assert spec_req.status == 201


def test_r2_m7_registered_event_schemas_validate_real_contracts() -> None:
    """M7 regression: all 71 registered event schemas reject invalid payloads and validate real fields."""
    from planner.bootstrap.modules import MANIFESTS
    from planner.bootstrap.schema_loader import build_schema_registry

    env = _build_env()
    reg = build_schema_registry(MANIFESTS)
    event_urns = [u for u in reg.urns() if ":event:" in u]
    assert len(event_urns) >= 71
    for urn in event_urns:
        assert len(reg.validate(urn, {"wrong": 42})) > 0, f"Event {urn} failed to reject invalid payload"

    plan_created_urn = "urn:planner:planning:event:plan-created:v1"
    valid_plan_created = {
        "plan_id": str(env.app.ids.new_id()),
        "workspace_id": str(env.workspace_id),
        "project_id": str(env.project_id),
        "alias": "spec-plan",
        "title": "Valid Plan",
        "purpose": "standard",
    }
    assert not reg.validate(plan_created_urn, valid_plan_created)
    assert len(reg.validate(plan_created_urn, {**valid_plan_created, "title": 123})) > 0
    missing_title = dict(valid_plan_created)
    missing_title.pop("title")
    assert len(reg.validate(plan_created_urn, missing_title)) > 0


def test_worker_heartbeat_maps_skm_version_and_returns_422_on_invalid_payload() -> None:
    """Blocker #1 regression: map capabilities.skm_version -> planner_version and return 422 on bad DTO."""
    from planner.modules.workspace.domain.host import HostArch, HostName, HostOs, HostPlatform, new_host
    from planner.modules.workspace.domain.worker import WorkerCapabilities, new_worker
    from planner.modules.workspace.ports import HostRepository, WorkerRepository

    env = _build_env()
    now = env.clock.now()
    meta = RequestMeta("seed-worker-hb", Surface.TEST, None, now)
    platform = HostPlatform(os=HostOs.LINUX, arch=HostArch.X86_64)
    with env.app.uow_factory(meta, readonly=False) as uow:
        uow.repo(HostRepository).add(
            new_host(host_id=env.host_id, name=HostName("worker-1-host"), platform=platform, now=now)
        )
        uow.repo(WorkerRepository).add(
            new_worker(
                worker_id=env.worker_id,
                workspace_id=env.workspace_id,
                host_id=env.host_id,
                principal_id=env.worker_principal_id,
                display_name="worker-1",
                capabilities=WorkerCapabilities(
                    runtimes=("fake",),
                    isolation_profiles=("worktree",),
                    max_concurrency=1,
                    labels=("initial",),
                    platform=platform,
                    planner_version="0.0.9",
                ),
                now=now,
            )
        )
        uow.commit()

    # Exact orch-worker RecordWorkerHeartbeatRequest with capabilities.skm_version (no planner_version)
    hb_res = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/heartbeat",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9001"}),
        body={
            "worker_id": str(env.worker_id),
            "capabilities": {
                "runtimes": ["fake"],
                "isolation_profiles": ["worktree"],
                "max_concurrency": 1,
                "labels": ["smoke"],
                "platform": {"os": "linux", "arch": "x86_64"},
                "skm_version": "0.1.0",
            },
        },
    )
    assert hb_res.status == 200
    hb_doc = hb_res.json()
    assert hb_doc["worker_id"] == str(env.worker_id)
    assert hb_doc["state"] == "online"
    assert hb_doc["last_heartbeat_at"]

    with env.app.uow_factory(meta, readonly=True) as uow:
        stored_worker = uow.repo(WorkerRepository).get(env.worker_id)
        assert stored_worker.capabilities is not None
        assert stored_worker.capabilities.planner_version == "0.1.0"

    # Malformed heartbeat payload returns HTTP 422 SCHEMA_INVALID (never HTTP 500)
    bad_hb = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/heartbeat",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9002"}),
        body={
            "worker_id": str(env.worker_id),
            "capabilities": {
                "runtimes": ["fake"],
                "isolation_profiles": ["worktree"],
                "max_concurrency": 1,
                "labels": [],
                "platform": {"os": "linux", "arch": "x86_64"},
                "planner_version": "0.1.0",
                "unexpected_extra_field": "boom",
            },
        },
    )
    assert bad_hb.status == 422
    assert bad_hb.headers["content-type"].startswith("application/problem+json")
    assert bad_hb.json()["code"] == "SCHEMA_INVALID"


def test_worker_seal_output_resolves_output_id_and_report_attempt_failure(  # noqa: PLR0915 -- full E2E flow
    monkeypatch: Any,
) -> None:
    """Blocker #2 regression: /outputs (SealOutput), output_id->output_digest in _stage_result, /failure."""
    import base64

    from planner.modules.execution.public import run_adhoc

    _ensure_orch_native(monkeypatch)
    env = _build_env()
    now = env.clock.now()
    meta = RequestMeta("seed-adhoc-outputs", Surface.TEST, None, now)

    # Seed an ad-hoc run with 2 READY tasks (prepare -> execute, accepts once output_digest is recorded)
    with env.app.uow_factory(meta, readonly=False) as uow:
        # Pause the default plan run so claim picks the ad-hoc run cleanly
        seed_run = uow.repo(RunRepository).get(env.run_id)
        uow.repo(RunRepository).save(
            replace(seed_run, status=RunStatus.PAUSED, row_version=seed_run.row_version + 1),
            expected_version=seed_run.row_version,
        )
        adhoc_scope_id = ScopeId(env.app.ids.new_id())
        uow.repo(ScopeRegistry).create(
            adhoc_scope_id, ScopeKind.RUN, parent=ScopeId(env.project_id), workspace_id=env.workspace_id
        )
        adhoc_run, _bundle, adhoc_tasks = run_adhoc(
            uow,
            workspace_id=env.workspace_id,
            project_id=env.project_id,
            scope_id=adhoc_scope_id,
            created_by=env.owner_id,
            request=AdhocRequestInput(
                request_id="adhoc-seal-1",
                title="Adhoc Seal Test",
                instruction_text="Produce a sealed output manifest and accept via output_id",
                work_kind="docs",
                write_scope=("README.md",),
            ),
            ids=env.app.ids,
            now=now,
        )
        task1 = adhoc_tasks[0]
        task2_id = TaskId(env.app.ids.new_id())
        task2 = replace(task1, id=task2_id, display_key="ADHOC-2", position=1)
        uow.repo(RunTaskRepository).add_many((task2,), ())
        uow.commit()

    claim_body = {
        "worker_id": str(env.worker_id),
        "host_id": str(env.host_id),
        "workspace_id": str(env.workspace_id),
        "offer": {
            "capabilities": ["fake"],
            "labels": [],
            "environment_kinds": ["git_worktree"],
            "isolation_profiles": ["worktree"],
        },
    }

    # 1. Claim task1 -> prepare -> execute
    claim_1 = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9101"}),
        body=claim_body,
    )
    assert claim_1.status == 200
    c1 = claim_1.json()
    assert c1["task_id"] == str(task1.id)
    claim1_obj = {
        "assignment_id": c1["assignment_id"],
        "attempt_id": c1["attempt_id"],
        "worker_id": str(env.worker_id),
        "fencing_token": c1["fencing_token"],
    }

    prep_begin = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c1['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9102"}),
        body={
            "claim": claim1_obj,
            "stage_id": "prepare",
            "round_no": 1,
            "input_digest": c1["instruction"]["input_digest"],
        },
    )
    assert prep_begin.status == 201
    prep_stage_id = prep_begin.json()["stage_record_id"]

    prep_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c1['assignment_id']}/stages/{prep_stage_id}/result",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9103"}),
        body={
            "claim": claim1_obj,
            "stage_record_id": prep_stage_id,
            "outcome_kind": "success",
            "outcome": {"environment_id": str(env.app.ids.new_id()), "kind": "git_worktree"},
            "evidence": [],
        },
    )
    assert prep_res.status == 200
    assert prep_res.json()["next"]["stage_id"] == "execute"

    step_secret = _make_orch_worker_runtime_secret(88)
    exec_begin = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c1['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9104"}),
        body={
            "claim": claim1_obj,
            "stage_id": "execute",
            "round_no": 1,
            "input_digest": prep_res.json()["next"]["input_digest"],
            "runtime_token_secret": step_secret,
        },
    )
    assert exec_begin.status == 201
    exec_stage_id = exec_begin.json()["stage_record_id"]
    exec_step_id = exec_begin.json()["step"]["step_id"]

    # Build a canonical skm-output-v2 manifest with 1 mount and 1 changed path
    repo_id = str(env.app.ids.new_id())
    base_sha = "1" * 40
    head_sha = "2" * 40
    tree_sha = "3" * 40
    blob_sha = "4" * 40
    path_b64 = base64.urlsafe_b64encode(b"README.md").decode("ascii").rstrip("=")
    canonical_tree_payload = json.dumps(
        [
            "skm-output-v2",
            [["primary", repo_id, "sha1", base_sha, head_sha, tree_sha, [[path_b64, f"100644 {blob_sha}"]]]],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    tree_digest = "sha256:" + hashlib.sha256(canonical_tree_payload).hexdigest()
    valid_manifest = {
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
        "changed_paths": [{"mount": "primary", "path_bytes": path_b64, "fingerprint": f"100644 {blob_sha}"}],
        "tree_digest": tree_digest,
    }

    # Upload a staged patch blob
    patch_bytes = b"--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-old\n+new\n"
    patch_digest = "sha256:" + hashlib.sha256(patch_bytes).hexdigest()
    patch_upload = _req(
        env.asgi,
        "POST",
        f"/api/v1/workspaces/{env.workspace_id}/blobs",
        query="media_type=text%2Fx-diff",
        headers=_auth(
            env.worker_token,
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(patch_bytes)),
                "Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9105",
                "SKM-Expected-Digest": patch_digest,
            },
        ),
        body=patch_bytes,
    )
    assert patch_upload.status == 201
    patch_blob = patch_upload.json()

    seal_url = f"/api/v1/worker/assignments/{c1['assignment_id']}/outputs"
    seal_body = {
        "claim": claim1_obj,
        "stage_record_id": exec_stage_id,
        "step_id": exec_step_id,
        "manifest": valid_manifest,
        "patch": {"staged_blob": patch_blob, "filename": "change.patch", "media_type": "text/x-diff"},
        "source": "executor",
    }

    # Assignment token is forbidden on /outputs (403)
    assert _req(env.asgi, "POST", seal_url, headers=_auth(step_secret), body=seal_body).status == 403

    # Tampered tree_digest is rejected (422 SCHEMA_INVALID)
    tampered_manifest = {**valid_manifest, "tree_digest": "sha256:" + ("0" * 64)}
    bad_digest_seal = _req(
        env.asgi,
        "POST",
        seal_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9106"}),
        body={**seal_body, "manifest": tampered_manifest, "patch": None},
    )
    assert bad_digest_seal.status == 422
    assert bad_digest_seal.json()["code"] == "SCHEMA_INVALID"

    # Stale fencing_token is rejected (409 LEASE_LOST)
    stale_seal = _req(
        env.asgi,
        "POST",
        seal_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9107"}),
        body={**seal_body, "claim": {**claim1_obj, "fencing_token": 999}, "patch": None},
    )
    assert stale_seal.status == 409
    assert stale_seal.json()["code"] == "LEASE_LOST"

    # Valid SealOutput -> 201 SealOutputResponse + idempotent replay
    seal_idem = "129f58d0-d040-485b-88cc-445cd75e9108"
    sealed_res = _req(
        env.asgi,
        "POST",
        seal_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": seal_idem}),
        body=seal_body,
    )
    assert sealed_res.status == 201
    sealed_doc = sealed_res.json()
    assert set(sealed_doc.keys()) == {"output_id", "manifest_digest", "seq"}
    UUID(sealed_doc["output_id"])
    assert sealed_doc["manifest_digest"].startswith("sha256:")
    assert sealed_doc["seq"] == 1

    sealed_replay = _req(
        env.asgi,
        "POST",
        seal_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": seal_idem}),
        body=seal_body,
    )
    assert sealed_replay.status == 201
    assert sealed_replay.headers.get("idempotency-replayed") == "true"
    assert sealed_replay.json() == sealed_doc

    # Forged / unknown output_id in RecordStageResult is rejected (422 INVALID_REFERENCE)
    forged_result = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c1['assignment_id']}/stages/{exec_stage_id}/result",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9109"}),
        body={
            "claim": claim1_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "outcome": {
                "step_id": exec_step_id,
                "role_result": {"summary": "done"},
                "output_id": str(env.app.ids.new_id()),
            },
            "evidence": [],
        },
    )
    assert forged_result.status == 422
    assert forged_result.json()["code"] == "INVALID_REFERENCE"

    # RecordStageResult with sealed output_id (and NO output_digest) resolves output_digest and ACCEPTS task
    exec_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c1['assignment_id']}/stages/{exec_stage_id}/result",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9110"}),
        body={
            "claim": claim1_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "outcome": {
                "step_id": exec_step_id,
                "role_result": {"summary": "completed via sealed output_id"},
                "output_id": sealed_doc["output_id"],
            },
            "evidence": [],
        },
    )
    assert exec_res.status == 200
    exec_doc = exec_res.json()
    assert exec_doc["task_status"] == "accepted"
    assert exec_doc["next"] == {"kind": "release", "release_reason": "accept"}

    with env.app.uow_factory(meta, readonly=True) as uow:
        t1_final = uow.repo(RunTaskRepository).get(task1.id)
        att1_final = uow.repo(AttemptRepository).get(AttemptId(UUID(c1["attempt_id"])))
        assert t1_final.status is TaskStatus.ACCEPTED
        assert t1_final.output_digest == sealed_doc["manifest_digest"]
        assert att1_final.output_digest == sealed_doc["manifest_digest"]
        assert att1_final.state is AttemptState.SUCCEEDED

    # Release after accept is an idempotent ACK preserving ACCEPTED
    rel1 = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c1['assignment_id']}/release",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9111"}),
        body={"claim": claim1_obj, "reason": "accept", "retain_environment": False},
    )
    assert rel1.status == 200
    assert rel1.json()["task_status"] == "accepted"

    # 2. Claim task2, begin prepare stage, then report host failure via POST /failure
    claim_2 = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9112"}),
        body=claim_body,
    )
    assert claim_2.status == 200
    c2 = claim_2.json()
    assert c2["task_id"] == str(task2_id)
    claim2_obj = {
        "assignment_id": c2["assignment_id"],
        "attempt_id": c2["attempt_id"],
        "worker_id": str(env.worker_id),
        "fencing_token": c2["fencing_token"],
    }
    prep2 = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c2['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9113"}),
        body={
            "claim": claim2_obj,
            "stage_id": "prepare",
            "round_no": 1,
            "input_digest": c2["instruction"]["input_digest"],
        },
    )
    assert prep2.status == 201
    prep2_stage_id = prep2.json()["stage_record_id"]

    fail_url = f"/api/v1/worker/assignments/{c2['assignment_id']}/failure"
    fail_body = {
        "claim": claim2_obj,
        "stage_record_id": prep2_stage_id,
        "error_class": "runtime_error",
        "detail": "host stage failed",
        "worktree_dirty": True,
    }

    # Assignment token forbidden on /failure (403)
    assert _req(env.asgi, "POST", fail_url, headers=_auth(env.assignment_token), body=fail_body).status == 403

    # Stale fencing_token rejected on /failure (409 LEASE_LOST)
    stale_fail = _req(
        env.asgi,
        "POST",
        fail_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9114"}),
        body={**fail_body, "claim": {**claim2_obj, "fencing_token": c2["fencing_token"] + 10}},
    )
    assert stale_fail.status == 409
    assert stale_fail.json()["code"] == "LEASE_LOST"

    # Valid ReportAttemptFailure -> 200, closes running stage, fails attempt, returns task to READY
    fail_idem = "129f58d0-d040-485b-88cc-445cd75e9115"
    fail_res = _req(
        env.asgi,
        "POST",
        fail_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": fail_idem}),
        body=fail_body,
    )
    assert fail_res.status == 200
    fail_doc = fail_res.json()
    assert fail_doc["recorded"] is True
    assert fail_doc["state"] == "released"
    assert fail_doc["attempt_state"] == "failed"
    assert fail_doc["task_status"] == "ready"
    assert int(fail_doc["fencing_epoch"]) > int(c2["fencing_token"])

    # Idempotency replay returns identical 200 response
    fail_replay = _req(
        env.asgi,
        "POST",
        fail_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": fail_idem}),
        body=fail_body,
    )
    assert fail_replay.status == 200
    assert fail_replay.headers.get("idempotency-replayed") == "true"
    assert fail_replay.json() == fail_doc

    with env.app.uow_factory(meta, readonly=True) as uow:
        t2_after = uow.repo(RunTaskRepository).get(task2_id)
        att2_after = uow.repo(AttemptRepository).get(AttemptId(UUID(c2["attempt_id"])))
        st2_after = uow.repo(AttemptRepository).get_stage(UUID(prep2_stage_id))
        assign2_after = uow.repo(AssignmentRepository).get(UUID(c2["assignment_id"]))
        assert t2_after.status is TaskStatus.READY
        assert t2_after.current_attempt_id is None
        assert t2_after.fencing_epoch == int(fail_doc["fencing_epoch"])
        assert att2_after.state is AttemptState.FAILED
        assert st2_after.state is StageState.FAILED
        assert st2_after.outcome_kind == "runtime_error"
        assert assign2_after.state is AssignmentState.RELEASED

    # Late write with the old fencing token is fenced with 409 LEASE_LOST
    late_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{c2['assignment_id']}/stages/{prep2_stage_id}/result",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9116"}),
        body={
            "claim": claim2_obj,
            "stage_record_id": prep2_stage_id,
            "outcome_kind": "success",
            "outcome": {"environment_id": str(env.app.ids.new_id())},
            "evidence": [],
        },
    )
    assert late_res.status == 409
    assert late_res.json()["code"] == "LEASE_LOST"
    assert adhoc_run.id is not None


def test_worker_stage_result_validates_output_id_when_output_digest_supplied(  # noqa: PLR0915 -- full M1 matrix
    monkeypatch: Any,
) -> None:
    """M1 regression: supplying output_digest must never bypass sealed output_id validation."""
    import base64

    from planner.modules.execution.public import run_adhoc

    _ensure_orch_native(monkeypatch)
    env = _build_env()
    now = env.clock.now()
    meta = RequestMeta("seed-m1-output-validation", Surface.TEST, None, now)

    with env.app.uow_factory(meta, readonly=False) as uow:
        seed_run = uow.repo(RunRepository).get(env.run_id)
        uow.repo(RunRepository).save(
            replace(seed_run, status=RunStatus.PAUSED, row_version=seed_run.row_version + 1),
            expected_version=seed_run.row_version,
        )
        adhoc_scope_id = ScopeId(env.app.ids.new_id())
        uow.repo(ScopeRegistry).create(
            adhoc_scope_id, ScopeKind.RUN, parent=ScopeId(env.project_id), workspace_id=env.workspace_id
        )
        _run, _bundle, adhoc_tasks = run_adhoc(
            uow,
            workspace_id=env.workspace_id,
            project_id=env.project_id,
            scope_id=adhoc_scope_id,
            created_by=env.owner_id,
            request=AdhocRequestInput(
                request_id="adhoc-m1-1",
                title="Adhoc M1 Validation Test",
                instruction_text="Validate output_id even when output_digest is also sent",
                work_kind="docs",
                write_scope=("README.md",),
            ),
            ids=env.app.ids,
            now=now,
        )
        task1 = adhoc_tasks[0]
        uow.commit()

    claim_res = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9201"}),
        body={
            "worker_id": str(env.worker_id),
            "host_id": str(env.host_id),
            "workspace_id": str(env.workspace_id),
            "offer": {
                "capabilities": ["fake"],
                "labels": [],
                "environment_kinds": ["git_worktree"],
                "isolation_profiles": ["worktree"],
            },
        },
    )
    assert claim_res.status == 200
    claimed = claim_res.json()
    claim_obj = {
        "assignment_id": claimed["assignment_id"],
        "attempt_id": claimed["attempt_id"],
        "worker_id": str(env.worker_id),
        "fencing_token": claimed["fencing_token"],
    }

    prep_begin = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9202"}),
        body={
            "claim": claim_obj,
            "stage_id": "prepare",
            "round_no": 1,
            "input_digest": claimed["instruction"]["input_digest"],
        },
    )
    assert prep_begin.status == 201
    prep_stage_id = prep_begin.json()["stage_record_id"]

    prep_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages/{prep_stage_id}/result",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9203"}),
        body={
            "claim": claim_obj,
            "stage_record_id": prep_stage_id,
            "outcome_kind": "success",
            "outcome": {"environment_id": str(env.app.ids.new_id()), "kind": "git_worktree"},
            "evidence": [],
        },
    )
    assert prep_res.status == 200

    exec_begin = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9204"}),
        body={
            "claim": claim_obj,
            "stage_id": "execute",
            "round_no": 1,
            "input_digest": prep_res.json()["next"]["input_digest"],
            "runtime_token_secret": _make_orch_worker_runtime_secret(89),
        },
    )
    assert exec_begin.status == 201
    exec_stage_id = exec_begin.json()["stage_record_id"]
    exec_step_id = exec_begin.json()["step"]["step_id"]

    repo_id = str(env.app.ids.new_id())
    base_sha, head_sha, tree_sha, blob_sha = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    path_b64 = base64.urlsafe_b64encode(b"README.md").decode("ascii").rstrip("=")
    canonical_tree_payload = json.dumps(
        [
            "skm-output-v2",
            [["primary", repo_id, "sha1", base_sha, head_sha, tree_sha, [[path_b64, f"100644 {blob_sha}"]]]],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    tree_digest = "sha256:" + hashlib.sha256(canonical_tree_payload).hexdigest()
    sealed_res = _req(
        env.asgi,
        "POST",
        f"/api/v1/worker/assignments/{claimed['assignment_id']}/outputs",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9205"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "step_id": exec_step_id,
            "manifest": {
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
            "patch": None,
            "source": "executor",
        },
    )
    assert sealed_res.status == 201
    sealed_doc = sealed_res.json()
    sealed_id = sealed_doc["output_id"]
    sealed_digest = sealed_doc["manifest_digest"]
    wrong_digest = "sha256:" + ("f" * 64)
    result_url = f"/api/v1/worker/assignments/{claimed['assignment_id']}/stages/{exec_stage_id}/result"

    # 1. Forged/unknown output_id WITH output_digest supplied at top level -> 422 INVALID_REFERENCE
    forged_with_digest = _req(
        env.asgi,
        "POST",
        result_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9206"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "output_digest": sealed_digest,
            "outcome": {"step_id": exec_step_id, "output_id": str(env.app.ids.new_id())},
            "evidence": [],
        },
    )
    assert forged_with_digest.status == 422
    assert forged_with_digest.json()["code"] == "INVALID_REFERENCE"

    # 2. Forged/unknown output_id WITH output_digest inside outcome -> 422 INVALID_REFERENCE
    forged_nested_digest = _req(
        env.asgi,
        "POST",
        result_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9207"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "output_id": str(env.app.ids.new_id()),
            "outcome": {"step_id": exec_step_id, "output_digest": sealed_digest},
            "evidence": [],
        },
    )
    assert forged_nested_digest.status == 422
    assert forged_nested_digest.json()["code"] == "INVALID_REFERENCE"

    # 3. Valid sealed output_id WITH conflicting/mismatched output_digest -> 422 SCHEMA_INVALID
    mismatched_top = _req(
        env.asgi,
        "POST",
        result_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9208"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "output_digest": wrong_digest,
            "outcome": {"step_id": exec_step_id, "output_id": sealed_id},
            "evidence": [],
        },
    )
    assert mismatched_top.status == 422
    assert mismatched_top.json()["code"] == "SCHEMA_INVALID"

    mismatched_nested = _req(
        env.asgi,
        "POST",
        result_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9209"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "outcome": {"step_id": exec_step_id, "output_id": sealed_id, "output_digest": wrong_digest},
            "evidence": [],
        },
    )
    assert mismatched_nested.status == 422
    assert mismatched_nested.json()["code"] == "SCHEMA_INVALID"

    # 4. Conflicting top-level vs outcome output_id or output_digest -> 422 SCHEMA_INVALID
    conflicting_ids = _req(
        env.asgi,
        "POST",
        result_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9210"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "output_id": sealed_id,
            "outcome": {"step_id": exec_step_id, "output_id": str(env.app.ids.new_id())},
            "evidence": [],
        },
    )
    assert conflicting_ids.status == 422
    assert conflicting_ids.json()["code"] == "SCHEMA_INVALID"

    # Rejections left the stage RUNNING and task EXECUTING with zero state corruption
    with env.app.uow_factory(meta, readonly=True) as uow:
        assert uow.repo(RunTaskRepository).get(task1.id).status is TaskStatus.EXECUTING
        assert uow.repo(AttemptRepository).get_stage(UUID(exec_stage_id)).state is StageState.RUNNING

    # 5. Valid sealed output_id WITH matching output_digest succeeds and accepts task
    matching_ok = _req(
        env.asgi,
        "POST",
        result_url,
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9211"}),
        body={
            "claim": claim_obj,
            "stage_record_id": exec_stage_id,
            "outcome_kind": "success",
            "output_digest": sealed_digest,
            "outcome": {"step_id": exec_step_id, "output_id": sealed_id},
            "evidence": [],
        },
    )
    assert matching_ok.status == 200
    assert matching_ok.json()["task_status"] == "accepted"
    with env.app.uow_factory(meta, readonly=True) as uow:
        assert uow.repo(RunTaskRepository).get(task1.id).output_digest == sealed_digest


def _seed_ready_version_gate_task(
    env: _FixtureEnv, display_key: str, position: int, *, max_units: int = 6
) -> tuple[TaskId, int]:
    meta = RequestMeta("seed-version-gate-task", Surface.TEST, None, env.clock.now())
    task_id = TaskId(env.app.ids.new_id())
    with env.app.uow_factory(meta, readonly=False) as uow:
        run_repo = uow.repo(RunRepository)
        run = run_repo.get(env.run_id)
        if run.max_units < max_units:
            run_repo.save(
                replace(run, max_units=max_units, row_version=run.row_version + 1),
                expected_version=run.row_version,
            )
        task_repo = uow.repo(RunTaskRepository)
        base_task = task_repo.get(env.task_id)
        ready_task = replace(
            base_task,
            id=task_id,
            display_key=display_key,
            position=position,
            status=TaskStatus.READY,
            current_attempt_id=None,
            attempt_count=0,
            fencing_epoch=0,
            declared_write_scope=(),
            row_version=1,
        )
        task_repo.add_many((ready_task,), ())
        uow.commit()
    with env.app.uow_factory(meta, readonly=True) as uow:
        return task_id, uow.repo(RunTaskRepository).get(task_id).row_version


def _assert_ready_unclaimed(env: _FixtureEnv, task_id: TaskId, expected_row_version: int) -> None:
    meta = RequestMeta("check-version-gate-task", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=True) as uow:
        task = uow.repo(RunTaskRepository).get(task_id)
        assert task.status is TaskStatus.READY
        assert task.attempt_count == 0
        assert task.current_attempt_id is None
        assert task.row_version == expected_row_version
        assert uow.repo(AssignmentRepository).active_for_task(task_id) is None


def _claim_offer_body(env: _FixtureEnv, worker_version: object) -> dict[str, Any]:
    return {
        "worker_id": str(env.worker_id),
        "host_id": str(env.host_id),
        "workspace_id": str(env.workspace_id),
        "worker_version": worker_version,
        "offer": {
            "capabilities": [],
            "labels": [],
            "environment_kinds": [],
            "isolation_profiles": [],
        },
    }


def test_worker_claim_version_gate(monkeypatch: Any) -> None:
    """Enforce strict SemVer 2.0.0 worker_version gate on claim without mutating unclaimed tasks."""
    _ensure_orch_native(monkeypatch)
    env = _build_env()
    ready_task_id, initial_rv = _seed_ready_version_gate_task(env, "P1.2", 2)
    _assert_ready_unclaimed(env, ready_task_id, initial_rv)

    for idx, old_version in enumerate(("0.0.9", "0.1.0-rc.1"), start=1):
        too_old = _req(
            env.asgi,
            "POST",
            "/api/v1/worker/assignments/claim",
            headers=_auth(
                env.worker_token,
                {"Idempotency-Key": f"129f58d0-d040-485b-88cc-445cd75e990{idx}"},
            ),
            body=_claim_offer_body(env, old_version),
        )
        assert too_old.status == 426
        assert too_old.json()["code"] == "CLIENT_TOO_OLD"
        _assert_ready_unclaimed(env, ready_task_id, initial_rv)

    for idx, bad_version in enumerate(
        ("0.2.0", "2.0.0", "not-semver", 123, " 0.1.0 ", "0.1.0-01", "0.1.0+a..b"), start=3
    ):
        bad_res = _req(
            env.asgi,
            "POST",
            "/api/v1/worker/assignments/claim",
            headers=_auth(
                env.worker_token,
                {"Idempotency-Key": f"129f58d0-d040-485b-88cc-445cd75e990{idx}"},
            ),
            body=_claim_offer_body(env, bad_version),
        )
        assert bad_res.status == 422
        assert bad_res.json()["code"] == "SCHEMA_INVALID"
        _assert_ready_unclaimed(env, ready_task_id, initial_rv)

    pre_ok = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": "129f58d0-d040-485b-88cc-445cd75e9910"}),
        body=_claim_offer_body(env, "0.1.1-rc.1+build.5"),
    )
    assert pre_ok.status == 200
    claimed = pre_ok.json()
    assert claimed["task_id"] == str(ready_task_id)
    meta = RequestMeta("verify-version-gate-claimed", Surface.TEST, None, env.clock.now())
    with env.app.uow_factory(meta, readonly=True) as uow:
        task = uow.repo(RunTaskRepository).get(ready_task_id)
        assert task.status is not TaskStatus.READY
        active = uow.repo(AssignmentRepository).active_for_task(ready_task_id)
        assert active is not None
        assert str(active.id) == claimed["assignment_id"]


def test_worker_claim_version_gate_settings_and_idempotency(monkeypatch: Any) -> None:
    """Enforce worker version gate before idempotency replay and respect min_version precedence."""
    _ensure_orch_native(monkeypatch)
    env = _build_env()

    claimed_task_id, rv_1 = _seed_ready_version_gate_task(env, "P1.2", 2)
    _assert_ready_unclaimed(env, claimed_task_id, rv_1)

    idem_key = "129f58d0-d040-485b-88cc-445cd75e9911"
    identical_body = _claim_offer_body(env, "0.1.0")
    ok_res = _req(
        env.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": idem_key}),
        body=identical_body,
    )
    assert ok_res.status == 200
    assert ok_res.json()["task_id"] == str(claimed_task_id)

    pending_task_id, rv_2 = _seed_ready_version_gate_task(env, "P1.3", 3)
    _assert_ready_unclaimed(env, pending_task_id, rv_2)

    # Raising minimum on a second app instance sharing the same UoW/idempotency store rejects identical body
    asgi_raised = create_app(env.app, settings={"execution.worker.min_version": "0.1.1"})
    replay_blocked = _req(
        asgi_raised,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token, {"Idempotency-Key": idem_key}),
        body=identical_body,
    )
    assert replay_blocked.status == 426
    assert replay_blocked.json()["code"] == "CLIENT_TOO_OLD"
    _assert_ready_unclaimed(env, pending_task_id, rv_2)

    # execution.worker.min_version takes precedence over api.min_client_version
    asgi_precedence = create_app(
        env.app,
        settings={"execution.worker.min_version": "0.1.2", "api.min_client_version": "0.1.0"},
    )
    below_worker_min = _req(
        asgi_precedence,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token),
        body=_claim_offer_body(env, "0.1.1"),
    )
    assert below_worker_min.status == 426
    assert below_worker_min.json()["code"] == "CLIENT_TOO_OLD"
    _assert_ready_unclaimed(env, pending_task_id, rv_2)

    # Fallback to api.min_client_version when execution.worker.min_version is absent
    asgi_client_min = create_app(env.app, settings={"api.min_client_version": "0.1.2"})
    below_client_min = _req(
        asgi_client_min,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token),
        body=_claim_offer_body(env, "0.1.1"),
    )
    assert below_client_min.status == 426
    assert below_client_min.json()["code"] == "CLIENT_TOO_OLD"
    _assert_ready_unclaimed(env, pending_task_id, rv_2)

    at_worker_min = _req(
        asgi_precedence,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers=_auth(env.worker_token),
        body=_claim_offer_body(env, "0.1.2"),
    )
    assert at_worker_min.status == 200
    assert at_worker_min.json()["task_id"] == str(pending_task_id)


def test_worker_request_digest_translates_canonical_error_to_422_schema_invalid() -> None:
    """Float and >i64 worker payloads map CanonicalError to ValidationFailed(SCHEMA_INVALID) -> HTTP 422."""
    import pytest

    from planner.entrypoints.api.routes.worker import _worker_request_digest
    from planner.kernel.error_codes import ErrorCode
    from planner.kernel.errors import ValidationFailed

    for bad_payload in (
        {"outcome": {"score": 0.5}},
        {"outcome": {"n": 9223372036854775808}},
    ):
        with pytest.raises(ValidationFailed) as exc_info:
            _worker_request_digest("execution.record_stage_result", bad_payload)
        assert exc_info.value.code is ErrorCode.SCHEMA_INVALID
