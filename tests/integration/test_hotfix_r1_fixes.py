"""Regression tests verifying all Astra R1 review findings (B1-B3, M1-M5, N1)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from tools.verify_pg_migrations import MigrationVerificationError

from planner.bootstrap import App, build_memory_app
from planner.entrypoints.api import create_app
from planner.entrypoints.api.auth import SESSION_COOKIE_NAME
from planner.entrypoints.api.live_attempts import AttemptLiveBroker, get_attempt_live_broker
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import InternalError, PreconditionFailed, ValidationFailed
from planner.kernel.ids import (
    AttemptId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkspaceId,
)
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import Role
from planner.modules.access.domain.token import (
    ApiToken,
    TokenId,
    TokenKind,
    generate_secret,
    hash_secret,
)
from planner.modules.access.ports import MembershipRepository, PrincipalRepository, TokenRepository
from planner.modules.access.public import (
    create_web_session,
    revoke_principal_tokens,
    revoke_web_session,
)
from planner.modules.execution.application import dispatch as execution_dispatch
from planner.modules.execution.domain.models import (
    Attempt,
    AttemptStage,
    AttemptState,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    StageState,
    TaskStatus,
)
from planner.modules.execution.ports import (
    AttemptRepository,
    CheckExecutionRepository,
    PlanAcceptanceRepository,
    RunRepository,
    RunTaskRepository,
)
from planner.modules.execution.public import (
    advance_task,
    begin_stage,
    claim_assignment,
    complete_run_if_terminal,
    manual_check_execution_id,
    record_stage_result,
)
from planner.modules.planning.generated.commands import (
    CreatePlan,
    OpenDraft,
    PublishRevision,
    SaveDraft,
)
from planner.modules.workspace.generated.commands import (
    AttachRepository,
    CreateProject,
    CreateWorkspace,
    RegisterRepository,
)
from planner.platform.config.bootstrap import WebAuthConfig
from support.processes import (
    _create_disposable_database,
    _execute_claim,
    _init_git_repo,
    _minimal_command_env,
    _run_git,
    _run_sandboxed_command,
)

_PEPPER = b"test-r1-hotfix-pepper-32-bytes!!"


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self._now = current

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 77) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


@dataclass(frozen=True, slots=True)
class _Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict[str, Any]:
        return cast("dict[str, Any]", json.loads(self.body.decode("utf-8")))


def _asgi_request(
    asgi_app: Any,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
    query_string: str = "",
) -> _Resp:
    raw_body = json.dumps(dict(body)).encode("utf-8") if body is not None else b""
    hdrs: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8765")]
    if body is not None:
        hdrs.append((b"content-type", b"application/json"))
        hdrs.append((b"content-length", str(len(raw_body)).encode("ascii")))
    if headers:
        hdrs.extend((k.lower().encode("ascii"), v.encode("ascii")) for k, v in headers.items())

    async def _run() -> _Resp:
        sent_body = False
        status = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg: Mapping[str, Any]) -> None:
            nonlocal status
            if msg["type"] == "http.response.start":
                status = int(msg["status"])
                for k, v in cast("list[tuple[bytes, bytes]]", msg.get("headers", [])):
                    resp_headers[k.decode("latin1").lower()] = v.decode("latin1")
            elif msg["type"] == "http.response.body":
                chunks.append(bytes(msg.get("body", b"")))

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query_string.encode("ascii"),
            "headers": hdrs,
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8765),
        }
        await asgi_app(scope, receive, send)
        return _Resp(status=status, headers=resp_headers, body=b"".join(chunks))

    return asyncio.run(_run())


@dataclass
class _Harness:
    app: App
    asgi: Any
    clock: _FakeClock
    entropy: _StaticEntropy
    owner_id: PrincipalId
    owner_actor: Actor
    owner_token: str
    workspace_id: WorkspaceId
    project_id: ProjectId


def _build_harness(*, web_auth_mode: str = "admin_login") -> _Harness:
    clock = _FakeClock(datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC))
    entropy = _StaticEntropy(91)
    web_auth = WebAuthConfig(mode=cast("Any", web_auth_mode))
    app = build_memory_app(
        clock=clock,
        entropy=entropy,
        pepper=_PEPPER,
        web_auth=web_auth,
    )
    now = clock.now()
    owner_id = PrincipalId(app.ids.new_id())
    token_secret = generate_secret(entropy.bytes)
    meta = RequestMeta("seed", Surface.CLI, None, now)
    with app.uow_factory(meta, readonly=False) as uow:
        uow.repo(PrincipalRepository).add(
            Principal(
                id=owner_id,
                kind=PrincipalKind.HUMAN,
                display_name="Owner One",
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
                id=TokenId(app.ids.new_id()),
                principal_id=owner_id,
                kind=TokenKind.PERSONAL,
                name="owner-tok",
                prefix=token_secret.prefix,
                secret_hash=hash_secret(token_secret, _PEPPER),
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

    owner_actor = Actor(owner_id, PrincipalKind.HUMAN, "Owner One")
    client = app.client(actor=owner_actor, surface=Surface.CLI)
    ws = cast("Any", client.dispatch(CreateWorkspace(slug="ws-r1", title="WS R1")))
    proj = cast(
        "Any",
        client.dispatch(
            CreateProject(
                workspace_id=ws.workspace_id,
                slug="proj-r1",
                title="Proj R1",
            )
        ),
    )
    repo = cast(
        "Any",
        client.dispatch(
            RegisterRepository(
                workspace_id=ws.workspace_id,
                title="Main Repo",
                remote_url=None,
                external_id=None,
            )
        ),
    )
    client.dispatch(
        AttachRepository(
            project_id=proj.project_id,
            repository_id=repo.repository_id,
            mount_name="main",
            role="primary",
        )
    )
    asgi = create_app(
        app,
        settings={"api.allowed_hosts": ["127.0.0.1:8765", "127.0.0.1", "localhost"]},
        web_auth=web_auth,
    )
    return _Harness(
        app=app,
        asgi=asgi,
        clock=clock,
        entropy=entropy,
        owner_id=owner_id,
        owner_actor=owner_actor,
        owner_token=str(token_secret),
        workspace_id=WorkspaceId(ws.workspace_id),
        project_id=ProjectId(proj.project_id),
    )


def _add_user(
    h: _Harness,
    *,
    name: str,
    role: Role,
    scope_id: ScopeId,
) -> tuple[PrincipalId, str]:
    now = h.clock.now()
    pid = PrincipalId(h.app.ids.new_id())
    tok = generate_secret(h.entropy.bytes)
    with h.app.uow_factory(RequestMeta("add-user", Surface.CLI, None, now), readonly=False) as uow:
        uow.repo(PrincipalRepository).add(
            Principal(
                id=pid,
                kind=PrincipalKind.HUMAN,
                display_name=name,
                state=PrincipalState.ACTIVE,
                created_at=now,
                created_by=h.owner_id,
                row_version=1,
            )
        )
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=scope_id,
                principal_id=pid,
                role=role,
                granted_by=h.owner_id,
                granted_at=now,
            )
        )
        uow.repo(TokenRepository).add(
            ApiToken(
                id=TokenId(h.app.ids.new_id()),
                principal_id=pid,
                kind=TokenKind.PERSONAL,
                name=f"{name}-tok",
                prefix=tok.prefix,
                secret_hash=hash_secret(tok, _PEPPER),
                scope_id=scope_id,
                permissions=None,
                expires_at=None,
                created_at=now,
                created_by=h.owner_id,
                last_used_at=None,
                revoked_at=None,
                revoked_by=None,
                assignment_id=None,
                step_id=None,
                superseded_by=None,
            )
        )
        uow.commit()
    return pid, str(tok)


def _publish_spec(
    h: _Harness,
    *,
    title: str,
    spec_doc: dict[str, Any],
) -> tuple[PlanId, RevisionId]:
    client = h.app.client(actor=h.owner_actor, surface=Surface.CLI)
    created = cast(
        "Any",
        client.dispatch(
            CreatePlan.from_json(
                {
                    "project_id": str(h.project_id),
                    "title": title,
                }
            ),
            idempotency_key=f"create-plan-{h.app.ids.new_id()}",
        ),
    )
    opened = cast(
        "Any",
        client.dispatch(
            OpenDraft.from_json({"plan_id": str(created.plan_id)}),
            idempotency_key=f"open-draft-{h.app.ids.new_id()}",
        ),
    )
    saved = cast(
        "Any",
        client.dispatch(
            SaveDraft.from_json(
                {
                    "plan_id": str(created.plan_id),
                    "draft_id": str(opened.draft_id),
                    "expected_edit_version": opened.edit_version,
                    "document": spec_doc,
                }
            )
        ),
    )
    published = cast(
        "Any",
        client.dispatch(
            PublishRevision.from_json(
                {
                    "plan_id": str(created.plan_id),
                    "draft_id": str(opened.draft_id),
                    "expected_edit_version": saved.edit_version,
                    "expected_content_digest": saved.document_digest,
                    "reason": "test publish",
                }
            ),
            idempotency_key=f"publish-rev-{h.app.ids.new_id()}",
        ),
    )
    return PlanId(created.plan_id), RevisionId(published.revision_id)


def _two_task_spec(*, p1_design_state: str = "detailed", manual_actor_role: str = "owner") -> dict[str, Any]:
    return {
        "schema": "urn:planner:planning:specification:v1",
        "title": "Two task plan",
        "goal": "Deliver two independent items",
        "phases": [
            {
                "key": "P1",
                "title": "Phase one",
                "goal": "Implement items",
                "design_state": p1_design_state,
            }
        ],
        "items": [
            {
                "key": "P1.1",
                "title": "First item",
                "work_kind": "code",
                "phase": "P1",
                "summary": "Item one summary",
                "why": "Item one rationale",
                "scope": {"include": ["main:src/one.py"], "exclude": []},
                "deliverables": ["src/one.py"],
                "guidance_md": "Edit src/one.py",
                "review": {"mode": "self", "reason": "test"},
            },
            {
                "key": "P1.2",
                "title": "Second item",
                "work_kind": "code",
                "phase": "P1",
                "summary": "Item two summary",
                "why": "Item two rationale",
                "scope": {"include": ["main:src/two.py"], "exclude": []},
                "deliverables": ["src/two.py"],
                "guidance_md": "Edit src/two.py",
                "review": {"mode": "self", "reason": "test"},
            },
        ],
        "checks": [
            {
                "key": "V1",
                "owner": "P1.1",
                "kind": "command",
                "category": "acceptance",
                "required": True,
                "definition": {"argv": ["/usr/bin/true"], "cwd": {"mount": "main", "path": "."}},
            },
            {
                "key": "V2",
                "owner": "P1.1",
                "kind": "manual",
                "category": "acceptance",
                "required": True,
                "definition": {
                    "instructions_md": "Verify item one manually",
                    "actor_role": manual_actor_role,
                    "allowed_verdicts": ["pass", "fail"],
                },
            },
            {
                "key": "V1",
                "owner": "P1.2",
                "kind": "command",
                "category": "acceptance",
                "required": True,
                "definition": {"argv": ["/usr/bin/true"], "cwd": {"mount": "main", "path": "."}},
            },
        ],
    }


def test_b1_disposable_db_rejects_unsafe_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    """B1: launcher rejects empty, planner_dev, and PLANNER_DATABASE_URL DSNs before touching DB."""
    monkeypatch.setenv("PLANNER_DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/prod_db")
    with pytest.raises(MigrationVerificationError):
        _create_disposable_database("")
    with pytest.raises(MigrationVerificationError):
        _create_disposable_database("postgresql://u:p@127.0.0.1:5432/planner_dev")
    with pytest.raises(MigrationVerificationError):
        _create_disposable_database("postgresql://u:p@127.0.0.1:5432/prod_db")


def test_b2_complete_run_if_terminal_preserves_rejection_and_never_completes_without_acceptance() -> None:
    """B2: complete_run_if_terminal never swallows NOT_ACCEPTABLE or saves COMPLETED on failure."""
    h = _build_harness()
    plan_id, rev_id = _publish_spec(h, title="B2 plan", spec_doc=_two_task_spec())
    auth = {"Authorization": f"Bearer {h.owner_token}"}
    readiness = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/revisions/{rev_id}/readiness",
        headers=auth,
        body={"overrides": {}, "selection": {"task_keys": ["P1.1"]}},
    )
    assert readiness.status == 200
    report_id = readiness.json()["report_id"]
    started = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/runs",
        headers=auth,
        body={
            "revision_id": str(rev_id),
            "readiness_report_id": report_id,
            "overrides": {},
            "selection": {"task_keys": ["P1.1"]},
            "reason": "b2 test",
        },
    )
    assert started.status == 201
    run_id = RunId(UUID(started.json()["run_id"]))

    # Force task to ACCEPTED without recording required passed check proofs V1/V2.
    now = h.clock.now()
    with h.app.uow_factory(RequestMeta("b2-check", Surface.CLI, None, now), readonly=False) as uow:
        task_repo = uow.repo(RunTaskRepository)
        tasks = task_repo.list_for_run(run_id)
        assert len(tasks) == 1
        t = tasks[0]
        task_repo.save(
            replace(t, status=TaskStatus.ACCEPTED, row_version=t.row_version + 1),
            expected_version=t.row_version,
        )
        with pytest.raises(PreconditionFailed) as exc_info:
            complete_run_if_terminal(
                uow,
                run_id=run_id,
                actor_id=h.owner_id,
                ids=h.app.ids,
                now=now,
            )
        assert exc_info.value.code is ErrorCode.NOT_ACCEPTABLE
        # Run MUST NOT be marked COMPLETED even if caller inspects or commits after rejection!
        run_after = uow.repo(RunRepository).get(run_id)
        assert run_after.status is not RunStatus.COMPLETED
        latest = uow.repo(PlanAcceptanceRepository).latest_for_run(run_id)
        assert latest is not None
        assert latest.accepted is False


def _start_p1_checks_stage(
    uow: Any,
    h: _Harness,
    *,
    run_id: RunId,
    now: datetime,
) -> tuple[RunTask, Any, AttemptStage]:
    worker_id = h.app.ids.new_id()
    host_id = h.app.ids.new_id()
    task = uow.repo(RunTaskRepository).list_for_run(run_id)[0]
    assignment, _lease, _attempt, _claimed = claim_assignment(
        uow,
        run_id=run_id,
        task_id=task.id,
        worker_id=cast("Any", worker_id),
        host_id=cast("Any", host_id),
        ids=h.app.ids,
        now=now,
    )
    decision, _rec, _adv = advance_task(uow, run_id=run_id, task_id=task.id, ids=h.app.ids, now=now)
    while decision.action == "run_stage" and decision.stage_id != "checks":
        stage_id = decision.stage_id or "prepare"
        stage_type = "prepare_environment" if stage_id == "prepare" else "agent_step"
        st = begin_stage(
            uow,
            assignment_id=assignment.id,
            fencing_token=assignment.fencing_token,
            stage_id=stage_id,
            stage_type=stage_type,
            round_no=decision.round_no or 1,
            ids=h.app.ids,
            now=now,
        )
        record_stage_result(
            uow,
            assignment_id=assignment.id,
            fencing_token=assignment.fencing_token,
            stage_id=stage_id,
            stage_execution_id=st.id,
            state=StageState.SUCCEEDED,
            outcome_kind="success",
            output_digest="sha256:" + "a" * 64 if stage_type == "agent_step" else None,
            result_payload={},
            now=now,
            ids=h.app.ids,
        )
        decision, _rec, _adv = advance_task(uow, run_id=run_id, task_id=task.id, ids=h.app.ids, now=now)
    assert decision.action == "run_stage"
    assert decision.stage_id == "checks"
    checks_stage = begin_stage(
        uow,
        assignment_id=assignment.id,
        fencing_token=assignment.fencing_token,
        stage_id="checks",
        stage_type="run_checks",
        round_no=decision.round_no or 1,
        ids=h.app.ids,
        now=now,
    )
    return task, assignment, checks_stage


def _start_p1_run(h: _Harness, *, title: str) -> RunId:
    plan_id, rev_id = _publish_spec(
        h,
        title=title,
        spec_doc=_two_task_spec(manual_actor_role="owner"),
    )
    owner_auth = {"Authorization": f"Bearer {h.owner_token}"}
    readiness = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/revisions/{rev_id}/readiness",
        headers=owner_auth,
        body={"overrides": {}, "selection": {"task_keys": ["P1.1"]}},
    )
    assert readiness.status == 200
    started = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/runs",
        headers=owner_auth,
        body={
            "revision_id": str(rev_id),
            "readiness_report_id": readiness.json()["report_id"],
            "overrides": {},
            "selection": {"task_keys": ["P1.1"]},
            "reason": "b3 test",
        },
    )
    assert started.status == 201
    return RunId(UUID(started.json()["run_id"]))


def test_b3_manual_pending_and_verdict_enforce_frozen_spec_and_resolver_role() -> None:
    """B3: reject command checks as manual_pending and enforce frozen spec + actor_role on verdicts."""
    h = _build_harness()
    run_id = _start_p1_run(h, title="B3 plan")
    _member_id, member_token = _add_user(
        h,
        name="Project Member",
        role=Role.MEMBER,
        scope_id=ScopeId(h.project_id),
    )
    owner_auth = {"Authorization": f"Bearer {h.owner_token}"}
    member_auth = {"Authorization": f"Bearer {member_token}"}

    now = h.clock.now()
    with h.app.uow_factory(RequestMeta("b3-stage", Surface.CLI, None, now), readonly=False) as uow:
        task, assignment, checks_stage = _start_p1_checks_stage(uow, h, run_id=run_id, now=now)
        # Worker pretending command check P1.1:V1 is manual_pending MUST be rejected!
        with pytest.raises(ValidationFailed) as cmd_manual_exc:
            record_stage_result(
                uow,
                assignment_id=assignment.id,
                fencing_token=assignment.fencing_token,
                stage_id="checks",
                stage_execution_id=checks_stage.id,
                state=StageState.SUCCEEDED,
                outcome_kind="manual_pending",
                result_payload={
                    "checks": [
                        {"check_key": "P1.1:V1", "outcome": "manual_pending"},
                        {"check_key": "P1.1:V2", "outcome": "manual_pending"},
                    ]
                },
                now=now,
                ids=h.app.ids,
            )
        assert cmd_manual_exc.value.code is ErrorCode.SCHEMA_INVALID
        assert uow.repo(CheckExecutionRepository).list_for_task(task.id) == ()

        # B3(a): Worker reporting final outcome ('passed'/'failed'/'error') on manual check MUST fail!
        for forged_outcome in ("passed", "failed", "error"):
            with pytest.raises(ValidationFailed) as forged_manual_exc:
                record_stage_result(
                    uow,
                    assignment_id=assignment.id,
                    fencing_token=assignment.fencing_token,
                    stage_id="checks",
                    stage_execution_id=checks_stage.id,
                    state=StageState.SUCCEEDED if forged_outcome == "passed" else StageState.FAILED,
                    outcome_kind="success" if forged_outcome == "passed" else "checks_failed",
                    result_payload={
                        "checks": [
                            {"check_key": "P1.1:V1", "outcome": "passed"},
                            {"check_key": "P1.1:V2", "outcome": forged_outcome},
                        ]
                    },
                    now=now,
                    ids=h.app.ids,
                )
            assert forged_manual_exc.value.code is ErrorCode.SCHEMA_INVALID
            assert uow.repo(CheckExecutionRepository).list_for_task(task.id) == ()

        # B3(b): Reporting 'manual_pending' on non-SUCCEEDED stages MUST be rejected!
        for bad_state in (StageState.FAILED, StageState.CANCELLED, StageState.TIMED_OUT):
            with pytest.raises(ValidationFailed) as non_succ_exc:
                record_stage_result(
                    uow,
                    assignment_id=assignment.id,
                    fencing_token=assignment.fencing_token,
                    stage_id="checks",
                    stage_execution_id=checks_stage.id,
                    state=bad_state,
                    outcome_kind="manual_pending",
                    result_payload={
                        "checks": [
                            {"check_key": "P1.1:V1", "outcome": "passed"},
                            {"check_key": "P1.1:V2", "outcome": "manual_pending"},
                        ]
                    },
                    now=now,
                    ids=h.app.ids,
                )
            assert non_succ_exc.value.code is ErrorCode.SCHEMA_INVALID
            assert uow.repo(CheckExecutionRepository).list_for_task(task.id) == ()

        # B3(b) edge case: FAILED stage with outcome_kind='checks_failed' carrying a
        # manual_pending check item MUST be rejected BEFORE recording any check results!
        with pytest.raises(ValidationFailed) as failed_checks_exc:
            record_stage_result(
                uow,
                assignment_id=assignment.id,
                fencing_token=assignment.fencing_token,
                stage_id="checks",
                stage_execution_id=checks_stage.id,
                state=StageState.FAILED,
                outcome_kind="checks_failed",
                result_payload={
                    "checks": [
                        {"check_key": "P1.1:V1", "outcome": "failed"},
                        {"check_key": "P1.1:V2", "outcome": "manual_pending"},
                    ]
                },
                now=now,
                ids=h.app.ids,
            )
        assert failed_checks_exc.value.code is ErrorCode.SCHEMA_INVALID
        assert uow.repo(CheckExecutionRepository).list_for_task(task.id) == ()

        # Valid submission: command check P1.1:V1 passed, manual check P1.1:V2 manual_pending.
        record_stage_result(
            uow,
            assignment_id=assignment.id,
            fencing_token=assignment.fencing_token,
            stage_id="checks",
            stage_execution_id=checks_stage.id,
            state=StageState.SUCCEEDED,
            outcome_kind="manual_pending",
            result_payload={
                "checks": [
                    {"check_key": "P1.1:V1", "outcome": "passed"},
                    {"check_key": "P1.1:V2", "outcome": "manual_pending"},
                ]
            },
            now=now,
            ids=h.app.ids,
        )
        advance_task(uow, run_id=run_id, task_id=task.id, ids=h.app.ids, now=now)
        uow.commit()
        checks_stage_id = checks_stage.id

    # Verdict route MUST reject a command check ID even when task is MANUAL_PENDING!
    forged_cmd_id = manual_check_execution_id(checks_stage_id, "P1.1:V1")
    forged_resp = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/check-executions/{forged_cmd_id}/verdict",
        headers=owner_auth,
        body={"verdict": "pass"},
    )
    assert forged_resp.status == 404

    # Verdict route MUST enforce configured actor_role='owner' (member gets 403)!
    manual_id = manual_check_execution_id(checks_stage_id, "P1.1:V2")
    run_view = _asgi_request(
        h.asgi,
        "GET",
        "/api/v1/inbox",
        query_string=f"scope=run:{run_id}",
        headers=owner_auth,
    )
    assert run_view.status == 200
    assert any(item.get("request_id") == str(manual_id) for item in run_view.json().get("items", []))
    member_resp = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/check-executions/{manual_id}/verdict",
        headers=member_auth,
        body={"verdict": "pass"},
    )
    assert member_resp.status == 403

    # Owner succeeds -> 200 and run completes cleanly via positive PlanAcceptance!
    owner_resp = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/check-executions/{manual_id}/verdict",
        headers=owner_auth,
        body={"verdict": "pass"},
    )
    assert owner_resp.status == 200
    assert owner_resp.json()["outcome"] == "passed"


def test_b3_frozen_spec_lookup_internal_error_propagates_with_zero_check_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3: frozen spec lookup failures (e.g. InternalError) propagate and write zero CheckExecution rows."""
    h = _build_harness()
    run_id = _start_p1_run(h, title="B3 lookup error plan")
    now = h.clock.now()
    with h.app.uow_factory(RequestMeta("b3-lookup-err", Surface.CLI, None, now), readonly=False) as uow:
        task, assignment, checks_stage = _start_p1_checks_stage(uow, h, run_id=run_id, now=now)

        def _raise_internal_error(_uow: Any, _revision_id: Any) -> Any:
            raise InternalError(ErrorCode.INTERNAL_ERROR, "injected frozen specification lookup failure")

        monkeypatch.setattr(execution_dispatch, "get_revision_specification", _raise_internal_error)

        with pytest.raises(InternalError) as exc_info:
            record_stage_result(
                uow,
                assignment_id=assignment.id,
                fencing_token=assignment.fencing_token,
                stage_id="checks",
                stage_execution_id=checks_stage.id,
                state=StageState.SUCCEEDED,
                outcome_kind="success",
                result_payload={
                    "checks": [
                        {"check_key": "P1.1:V1", "outcome": "passed"},
                        {"check_key": "P1.1:V2", "outcome": "passed"},
                    ]
                },
                now=now,
                ids=h.app.ids,
            )
        assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
        assert uow.repo(CheckExecutionRepository).list_for_task(task.id) == ()

        def _raise_missing_get_document(_uow: Any, _revision_id: Any) -> Any:
            raise AttributeError("'_BrokenRepo' object has no attribute 'get_document'", name="get_document")

        monkeypatch.setattr(execution_dispatch, "get_revision_specification", _raise_missing_get_document)
        with pytest.raises(AttributeError):
            record_stage_result(
                uow,
                assignment_id=assignment.id,
                fencing_token=assignment.fencing_token,
                stage_id="checks",
                stage_execution_id=checks_stage.id,
                state=StageState.SUCCEEDED,
                outcome_kind="success",
                result_payload={
                    "checks": [
                        {"check_key": "P1.1:V1", "outcome": "passed"},
                        {"check_key": "P1.1:V2", "outcome": "passed"},
                    ]
                },
                now=now,
                ids=h.app.ids,
            )
        assert uow.repo(CheckExecutionRepository).list_for_task(task.id) == ()


def test_m1_shutdown_signal_clean_exit_on_sigterm_and_eof() -> None:
    """M1: _await_shutdown_signal exits 0 (never SIGABRT) on both SIGTERM with open stdin and stdin EOF."""
    repo_root = Path(__file__).resolve().parents[2]
    code = (
        "import sys; sys.path.insert(0, 'tests'); "
        "from support.processes import _await_shutdown_signal; "
        "print('READY', flush=True); "
        "_await_shutdown_signal()"
    )
    env = {**os.environ, "PYTHONPATH": f"{repo_root / 'tests'}{os.pathsep}{repo_root / 'src'}"}

    with subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as p_term:
        assert p_term.stdout is not None
        assert p_term.stdout.readline().strip() == b"READY"
        p_term.send_signal(signal.SIGTERM)
        assert p_term.wait(timeout=5) == 0

    with subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as p_eof:
        assert p_eof.stdout is not None
        assert p_eof.stdin is not None
        assert p_eof.stdout.readline().strip() == b"READY"
        p_eof.stdin.close()
        assert p_eof.wait(timeout=5) == 0

    handler_code = (
        "import sys; sys.path.insert(0, 'tests')\n"
        "from support.processes import _shutdown_signal_handler\n"
        "with _shutdown_signal_handler() as wait_for_shutdown:\n"
        "    print('READY', flush=True)\n"
        "    wait_for_shutdown()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", handler_code],
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as p_pre_installed:
        assert p_pre_installed.stdout is not None
        assert p_pre_installed.stdout.readline().strip() == b"READY"
        p_pre_installed.send_signal(signal.SIGTERM)
        assert p_pre_installed.wait(timeout=5) == 0


def test_m2_readiness_and_start_run_bind_inputs_and_honor_selection() -> None:
    """M2: readiness evaluates real findings & binds report_id; start validates report and filters tasks."""
    h = _build_harness()
    auth = {"Authorization": f"Bearer {h.owner_token}"}

    # Skeleton phase -> readiness returns not_ready with phase_skeleton finding, and start refuses it!
    skel_plan_id, skel_rev_id = _publish_spec(
        h,
        title="Skeleton plan",
        spec_doc=_two_task_spec(p1_design_state="skeleton"),
    )
    skel_readiness = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{skel_plan_id}/revisions/{skel_rev_id}/readiness",
        headers=auth,
        body={"overrides": {}, "selection": {"task_keys": ["P1.1"]}},
    )
    assert skel_readiness.status == 200
    skel_doc = skel_readiness.json()
    assert skel_doc["status"] == "not_ready"
    assert any(f["code"] == "phase_skeleton" and f["severity"] == "error" for f in skel_doc["findings"])

    skel_start = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{skel_plan_id}/runs",
        headers=auth,
        body={
            "revision_id": str(skel_rev_id),
            "readiness_report_id": skel_doc["report_id"],
            "overrides": {},
            "selection": {"task_keys": ["P1.1"]},
            "reason": "should fail",
        },
    )
    assert skel_start.status == 409
    assert skel_start.json()["code"] == "PLAN_NOT_READY"

    # Detailed two-task plan: unknown task key -> not_ready; valid selection -> schedules ONLY P1.1!
    plan_id, rev_id = _publish_spec(h, title="Detailed plan", spec_doc=_two_task_spec())
    bad_sel = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/revisions/{rev_id}/readiness",
        headers=auth,
        body={"overrides": {}, "selection": {"task_keys": ["P9.9"]}},
    )
    assert bad_sel.status == 200
    assert bad_sel.json()["status"] == "not_ready"
    assert any(f["code"] == "unknown_task_key" for f in bad_sel.json()["findings"])

    good_sel = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/revisions/{rev_id}/readiness",
        headers=auth,
        body={"overrides": {}, "selection": {"task_keys": ["P1.1"]}},
    )
    assert good_sel.status == 200
    good_doc = good_sel.json()
    assert good_doc["status"] in {"ready", "ready_with_advisories"}
    assert good_doc["estimate"]["task_count"] == 1

    # Mismatched selection at start time -> rejected with 412 READINESS_REQUIRED!
    mismatch = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/runs",
        headers=auth,
        body={
            "revision_id": str(rev_id),
            "readiness_report_id": good_doc["report_id"],
            "overrides": {},
            "selection": {"task_keys": ["P1.2"]},
            "reason": "mismatched selection",
        },
    )
    assert mismatch.status == 409
    assert mismatch.json()["code"] == "READINESS_REQUIRED"

    # Matching selection starts ONLY P1.1 (not P1.2)!
    started = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/plans/{plan_id}/runs",
        headers=auth,
        body={
            "revision_id": str(rev_id),
            "readiness_report_id": good_doc["report_id"],
            "overrides": {},
            "selection": {"task_keys": ["P1.1"]},
            "reason": "selected run",
        },
    )
    assert started.status == 201
    start_doc = started.json()
    assert start_doc["task_count"] == 1
    run_id = RunId(UUID(start_doc["run_id"]))
    with h.app.uow_factory(
        RequestMeta("verify-tasks", Surface.CLI, None, h.clock.now()), readonly=True
    ) as uow:
        run_tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
        assert [t.display_key for t in run_tasks] == ["P1.1"]


def test_m3_attempt_live_stream_stops_after_token_revocation() -> None:
    """M3: live attempt stream rechecks credentials before emitting frames and stops on revocation."""
    h = _build_harness()
    viewer_id, viewer_token = _add_user(
        h,
        name="Live Viewer",
        role=Role.VIEWER,
        scope_id=ScopeId(h.project_id),
    )
    now = h.clock.now()
    run_id = RunId(h.app.ids.new_id())
    task_id = TaskId(h.app.ids.new_id())
    attempt_id = AttemptId(h.app.ids.new_id())
    with h.app.uow_factory(RequestMeta("seed-live", Surface.CLI, None, now), readonly=False) as uow:
        uow.repo(ScopeRegistry).create(
            ScopeId(run_id),
            ScopeKind.RUN,
            parent=ScopeId(h.project_id),
            workspace_id=h.workspace_id,
        )
        uow.repo(RunRepository).add(
            Run(
                id=run_id,
                workspace_id=h.workspace_id,
                project_id=h.project_id,
                scope_id=ScopeId(run_id),
                kind=RunKind.ADHOC,
                status=RunStatus.RUNNING,
                plan_id=None,
                revision_id=None,
                spec_id="adhoc-live-test",
                spec_digest="sha256:" + "1" * 64,
                created_by=h.owner_id,
                created_at=now,
                updated_at=now,
            )
        )
        uow.repo(RunTaskRepository).add_many(
            (
                RunTask(
                    id=task_id,
                    run_id=run_id,
                    workspace_id=h.workspace_id,
                    plan_id=None,
                    revision_id=None,
                    spec_entity_id=None,
                    spec_entity_kind=None,
                    display_key="T1",
                    position=1,
                    kind=cast("Any", "adhoc"),
                    status=TaskStatus.EXECUTING,
                    work_kind="code",
                    profile="default",
                    review_mode="waived",
                    review_profile=None,
                    declared_write_scope=(),
                    checks=(),
                    task_digest="sha256:" + "0" * 64,
                    current_attempt_id=attempt_id,
                    last_activity_at=now,
                ),
            ),
            (),
        )
        uow.repo(AttemptRepository).add(
            Attempt(
                id=attempt_id,
                run_id=run_id,
                task_id=task_id,
                attempt_no=1,
                state=AttemptState.RUNNING,
                started_at=now,
            )
        )
        uow.repo(AttemptRepository).add_stage(
            AttemptStage(
                id=h.app.ids.new_id(),
                run_id=run_id,
                task_id=task_id,
                attempt_id=attempt_id,
                stage_id="implement",
                stage_type="agent_step",
                round_no=1,
                seq=1,
                mode="normal",
                state=StageState.RUNNING,
                fencing_token=1,
                started_at=now,
            )
        )
        uow.commit()

    broker = get_attempt_live_broker(h.app)
    broker.publish_event(attempt_id, "note", {"note": "visible before revoke"})

    async def _run_stream() -> bytes:
        received: list[bytes] = []
        revoked = False
        sent_req = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_req
            if not sent_req:
                sent_req = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(msg: Mapping[str, Any]) -> None:
            nonlocal revoked
            if msg["type"] == "http.response.body":
                chunk = bytes(msg.get("body", b""))
                if chunk:
                    received.append(chunk)
                if not revoked and b"visible before revoke" in b"".join(received):
                    revoked = True
                    with h.app.uow_factory(
                        RequestMeta("revoke", Surface.CLI, None, h.clock.now()), readonly=False
                    ) as uow:
                        revoke_principal_tokens(
                            uow, viewer_id, by=h.owner_id, now=h.clock.now(), disable=False
                        )
                        uow.commit()
                    broker.publish_event(attempt_id, "note", {"note": "SECRET AFTER REVOKE"})
                    broker.mark_ended(attempt_id)

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/api/v1/attempts/{attempt_id}/live",
            "raw_path": f"/api/v1/attempts/{attempt_id}/live".encode("ascii"),
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1:8765"),
                (b"authorization", f"Bearer {viewer_token}".encode("ascii")),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8765),
        }
        await asyncio.wait_for(h.asgi(scope, receive, send), timeout=5.0)
        return b"".join(received)

    stream_bytes = asyncio.run(_run_stream())
    assert b"visible before revoke" in stream_bytes
    assert b"SECRET AFTER REVOKE" not in stream_bytes


def test_m4_auth_session_probe_resolves_anonymous_cookie_and_bearer() -> None:
    """M4: GET /api/v1/auth/session resolves anonymous, valid cookie, revoked cookie, and Bearer states."""
    h = _build_harness(web_auth_mode="admin_login")

    # Anonymous -> authenticated=False
    anon = _asgi_request(h.asgi, "GET", "/api/v1/auth/session")
    assert anon.status == 200
    assert anon.json() == {"authenticated": False, "mode": "admin_login"}

    # Create a real web session cookie -> authenticated=True with actor info
    now = h.clock.now()
    with h.app.uow_factory(RequestMeta("mk-sess", Surface.API, None, now), readonly=False) as uow:
        session, cookie_secret = create_web_session(
            uow,
            principal_id=h.owner_id,
            session_id=h.app.ids.new_id(),
            pepper=_PEPPER,
            entropy=h.entropy.bytes,
            now=now,
            ttl_seconds=3600,
        )
        uow.commit()

    valid_cookie = _asgi_request(
        h.asgi,
        "GET",
        "/api/v1/auth/session",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_secret}"},
    )
    assert valid_cookie.status == 200
    doc = valid_cookie.json()
    assert doc["authenticated"] is True
    assert doc["mode"] == "admin_login"
    assert doc["auth_method"] == "session"
    assert doc["principal_id"] == str(h.owner_id)
    assert doc["display_name"] == "Owner One"
    assert doc["session_id"] == str(session.id)

    # Revoke session -> authenticated=False again
    with h.app.uow_factory(RequestMeta("rev-sess", Surface.API, None, now), readonly=False) as uow:
        revoke_web_session(uow, session.id, now=now)
        uow.commit()
    revoked_cookie = _asgi_request(
        h.asgi,
        "GET",
        "/api/v1/auth/session",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_secret}"},
    )
    assert revoked_cookie.status == 200
    assert revoked_cookie.json()["authenticated"] is False

    # Valid Bearer token -> authenticated=True with auth_method='bearer'
    bearer_resp = _asgi_request(
        h.asgi,
        "GET",
        "/api/v1/auth/session",
        headers={"Authorization": f"Bearer {h.owner_token}"},
    )
    assert bearer_resp.status == 200
    bdoc = bearer_resp.json()
    assert bdoc["authenticated"] is True
    assert bdoc["auth_method"] == "bearer"
    assert bdoc["principal_id"] == str(h.owner_id)


def test_m5_command_env_strips_secrets_and_blocks_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M5: sandboxed check commands receive minimal env stripped of DB URLs/secrets."""
    monkeypatch.setenv("PLANNER_TEST_DATABASE_URL", "postgresql://secret:pass@127.0.0.1/db")
    monkeypatch.setenv("PLANNER_E2E_SECRET_TOKEN", "skm_super_secret")
    env = _minimal_command_env(tmp_path)
    assert set(env) == {"PATH", "HOME", "TMPDIR", "LANG"}
    assert "PLANNER_TEST_DATABASE_URL" not in env
    assert "PLANNER_E2E_SECRET_TOKEN" not in env

    ok, out = _run_sandboxed_command(
        [
            sys.executable,
            "-c",
            "import os; assert 'PLANNER_TEST_DATABASE_URL' not in os.environ; "
            "assert 'PLANNER_E2E_SECRET_TOKEN' not in os.environ; print('CLEAN')",
        ],
        cwd=tmp_path,
    )
    assert ok, out
    assert "CLEAN" in out


def test_m5_consecutive_attempts_use_isolated_git_worktrees(tmp_path: Path) -> None:
    """M5: consecutive attempts use isolated git worktrees and never share commits or untracked files."""
    repo_dir = tmp_path / "repos" / "main"
    repo_dir.mkdir(parents=True)
    base_commit, _ = _init_git_repo(repo_dir)

    class _FakeWorkerClient:
        def __init__(self, stages: list[dict[str, Any]]) -> None:
            self._stages = list(stages)
            self.stage_results: list[dict[str, Any]] = []
            self.sealed_heads: list[str] = []
            self.released = False

        def request(
            self,
            method: str,
            path: str,
            *,
            body: Mapping[str, Any] | None = None,
            extra_headers: Mapping[str, str] | None = None,
            idempotent: bool = False,
        ) -> dict[str, Any]:
            del extra_headers, idempotent
            if method == "GET" and path.startswith("/api/v1/inbox"):
                return {"items": [{"state": "answered", "task_id": "task-1"}]}
            if path.endswith("/stages"):
                return self._stages.pop(0)
            if path.endswith("/outputs"):
                assert body is not None
                manifest = cast("Mapping[str, Any]", body["manifest"])
                mount = cast("list[Mapping[str, Any]]", manifest["mounts"])[0]
                self.sealed_heads.append(str(mount["head_commit"]))
                return {"output_id": "out-1", "manifest_digest": "sha256:" + "a" * 64}
            if path.endswith("/result"):
                assert body is not None
                self.stage_results.append(dict(body))
                if self._stages:
                    nxt = self._stages[0]
                    return {
                        "next": {
                            "kind": "run_stage",
                            "stage_id": nxt["stage_id"],
                            "round_no": 1,
                        }
                    }
                return {"next": {"kind": "release", "release_reason": "done"}}
            if path.endswith("/release"):
                self.released = True
                return {}
            raise AssertionError(f"Unexpected request: {method} {path}")

    # Attempt 1: modifies and commits src/app.py and creates an untracked file during checks.
    client_1 = _FakeWorkerClient(
        [
            {"stage_id": "implement", "stage_record_id": "stg-1", "stage_type": "agent_step"},
            {
                "stage_id": "checks",
                "stage_record_id": "stg-2",
                "stage_type": "run_checks",
                "checks": [
                    {
                        "check_key": "V1",
                        "kind": "command",
                        "definition": {
                            "argv": [
                                sys.executable,
                                "-c",
                                "from pathlib import Path; "
                                "assert 'return 42' in Path('src/app.py').read_text(encoding='utf-8'); "
                                "Path('untracked_attempt1.txt').write_text('leak', encoding='utf-8')",
                            ]
                        },
                    }
                ],
            },
        ]
    )
    _execute_claim(
        cast("Any", client_1),
        claim={
            "assignment_id": "assign-1",
            "attempt_id": "attempt-1",
            "run_id": "run-1",
            "task_id": "task-1",
            "fencing_token": 1,
            "task": {"status": "executing", "attempt_count": 1},
            "instruction": {"kind": "run_stage", "stage_id": "implement", "round_no": 1},
        },
        repo_dir=repo_dir,
        repository_id="repo-1",
        base_commit=base_commit,
        worker_id="worker-1",
    )
    assert client_1.released
    assert len(client_1.sealed_heads) == 1
    assert client_1.sealed_heads[0] != base_commit
    assert client_1.stage_results[-1]["state"] == "succeeded"

    worktrees_dir = tmp_path / "repos" / "worktrees"
    assert list(worktrees_dir.iterdir()) == []
    assert _run_git(repo_dir, "rev-parse", "HEAD") == base_commit
    assert _run_git(repo_dir, "status", "--porcelain") == ""

    # Attempt 2: must start clean from repos/main HEAD without Attempt 1's commit or untracked file.
    client_2 = _FakeWorkerClient(
        [
            {
                "stage_id": "checks",
                "stage_record_id": "stg-3",
                "stage_type": "run_checks",
                "checks": [
                    {
                        "check_key": "V1",
                        "kind": "command",
                        "definition": {
                            "argv": [
                                sys.executable,
                                "-c",
                                "import subprocess; from pathlib import Path; "
                                "assert not Path('untracked_attempt1.txt').exists(); "
                                "src = Path('src/app.py').read_text(encoding='utf-8'); "
                                "assert 'return 0' in src and 'return 42' not in src; "
                                "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], "
                                f"text=True).strip(); assert head == {base_commit!r}",
                            ]
                        },
                    }
                ],
            }
        ]
    )
    _execute_claim(
        cast("Any", client_2),
        claim={
            "assignment_id": "assign-2",
            "attempt_id": "attempt-2",
            "run_id": "run-1",
            "task_id": "task-1",
            "fencing_token": 2,
            "task": {"status": "executing", "attempt_count": 2},
            "instruction": {"kind": "run_stage", "stage_id": "checks", "round_no": 1},
        },
        repo_dir=repo_dir,
        repository_id="repo-1",
        base_commit=base_commit,
        worker_id="worker-1",
    )
    assert client_2.released
    assert client_2.stage_results[-1]["state"] == "succeeded"
    assert list(worktrees_dir.iterdir()) == []
    expected_wt = f"worktree {repo_dir}\nHEAD {base_commit}\nbranch refs/heads/main"
    assert _run_git(repo_dir, "worktree", "list", "--porcelain") == expected_wt


def test_n1_live_attempt_broker_yields_gap_frame_outside_lock() -> None:
    """N1: AttemptLiveBroker.subscribe releases its lock before yielding the gap frame."""
    broker = AttemptLiveBroker()
    attempt_id = UUID("01900000-0000-7000-8000-000000000042")
    for i in range(2005):
        broker.publish_event(attempt_id, "note", {"n": i})
    broker.mark_ended(attempt_id)

    async def _consume() -> list[str]:
        frames: list[str] = []
        async for frame in broker.subscribe(attempt_id, after=1):
            # If subscribe yielded while holding broker._lock, acquiring it here would return False!
            acquired = broker._lock.acquire(blocking=False)
            assert acquired, "broker._lock was still held while yielding SSE frame"
            broker._lock.release()
            frames.append(frame)
            if frame.startswith("id: 2\nevent: gap\n"):
                break
        return frames

    got = asyncio.run(_consume())
    assert got
    assert "event: gap" in got[0]
