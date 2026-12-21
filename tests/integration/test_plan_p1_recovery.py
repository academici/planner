"""Integration tests for P1 recovery criteria (R1-R3) against planner commit 22836476."""

from __future__ import annotations

import json
import signal
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any, cast
from uuid import UUID, uuid5

import pytest
from tests.integration.test_cross_product_compat_smoke import _live_planner_server
from tests.integration.test_hotfix_r1_fixes import (
    _add_user,
    _asgi_request,
    _build_harness,
    _two_task_spec,
)
from tests.integration.test_plan_worker import (
    _completed_one_assignment,
    _install_sigkill_after_agent_step,
    _read_run_scope,
    _read_run_state,
    _recover_confirmed_agent_step,
    _run_worker_with_kill_hook,
    _worker_cli_command,
    _worker_env,
    _write_scenario_stage_script,
    example,
    register,
    start,
)

from planner.entrypoints.api._asgi import JSONResponse
from planner.entrypoints.api.etag import encode_etag
from planner.entrypoints.api.routes import worker as worker_routes
from planner.kernel.ids import HostId, RunId, ScopeId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.access.domain.roles import Role
from planner.modules.execution.ports import CheckExecutionRepository, PlanAcceptanceRepository
from planner.modules.execution.public import (
    AssignmentRepository,
    AttemptRepository,
    AttemptState,
    RunRepository,
    RunStatus,
    RunTaskRepository,
    StageState,
    TaskStatus,
    advance_task,
    begin_stage,
    claim_assignment,
    expire_leases,
    record_stage_result,
    schedule_ready_tasks,
)
from planner.sdk import RegisterHost, RegisterWorker


def _register_second_worker(h: Any) -> tuple[Any, Any]:
    client = h.app.client(actor=h.owner_actor, surface=Surface.CLI)
    host = client.dispatch(
        RegisterHost.from_json({"name": "host-2", "platform": {"os": "linux", "arch": "x86_64"}})
    )
    worker = client.dispatch(
        RegisterWorker.from_json(
            {
                "workspace_id": str(h.workspace_id),
                "host_id": str(host.host_id),
                "display_name": "pilot-2",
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
    )
    return host, worker


def _expire_now(h: Any) -> None:
    cut = max(h.clock.now(), h.app.clock.now(), datetime.now(UTC)) + timedelta(hours=1)
    with h.app.uow_factory(RequestMeta("expire", Surface.TEST, None, h.clock.now()), readonly=False) as u:
        assert expire_leases(u, now=cut) == 1
        assert expire_leases(u, now=cut) == 0
        u.commit()


def _install_sigkill_before_seal(
    monkeypatch: pytest.MonkeyPatch,
    proc_ref: list[subprocess.Popen[str] | None],
) -> list[bool]:
    killed: list[bool] = []

    async def block_seal(*_args: Any, **_kwargs: Any) -> Any:
        proc = proc_ref[0]
        if proc is not None and proc.poll() is None and not killed:
            proc.kill()
            killed.append(True)
        return JSONResponse({"error": "killed_before_seal"}, status_code=503)

    monkeypatch.setattr(worker_routes, "_seal_output", block_seal)
    return killed


def _three_item_conflict_spec() -> dict[str, Any]:
    doc = _two_task_spec()
    doc["goal"] = "Hold conflicting path while an independent item finishes"
    doc["items"][0]["scope"]["include"] = ["main:src/shared.py"]
    doc["items"][0]["deliverables"] = ["src/shared.py"]
    doc["items"][1]["scope"]["include"] = ["main:src/shared.py"]
    doc["items"][1]["deliverables"] = ["src/shared.py"]
    doc["items"].append(
        {
            "key": "P1.3",
            "title": "Independent item",
            "work_kind": "code",
            "phase": "P1",
            "summary": "Item three summary",
            "why": "Item three rationale",
            "scope": {"include": ["main:src/independent.py"], "exclude": []},
            "deliverables": ["src/independent.py"],
            "guidance_md": "Edit src/independent.py",
            "review": {"mode": "self", "reason": "test"},
        }
    )
    # Items without units derive their write footprint from change_hints, not scope.include.
    # An omitted footprint is unknown and conflicts with every other item.
    for item in doc["items"]:
        item["change_hints"] = [
            {"mount": "main", "pattern": item["deliverables"][0], "change": "modify"}
        ]
    doc["checks"] = [
        {
            "key": "V1",
            "owner": owner,
            "kind": "command",
            "category": "acceptance",
            "required": True,
            "definition": {"argv": ["/usr/bin/true"], "cwd": {"mount": "main", "path": "."}},
        }
        for owner in ("P1.1", "P1.2", "P1.3")
    ]
    return doc


def _read_tasks_by_key(h: Any, run_id: RunId) -> dict[str, dict[str, Any]]:
    resp = _asgi_request(
        h.asgi,
        "GET",
        f"/api/v1/runs/{run_id}/tasks",
        headers={"Authorization": f"Bearer {h.owner_token}"},
    )
    assert resp.status == 200, resp.json()
    return {str(task["display_key"]): cast("dict[str, Any]", task) for task in resp.json()["tasks"]}


def _read_timeline_counts(h: Any, run_id: RunId) -> Counter[str]:
    resp = _asgi_request(
        h.asgi,
        "GET",
        f"/api/v1/runs/{run_id}/timeline",
        headers={"Authorization": f"Bearer {h.owner_token}"},
    )
    assert resp.status == 200, resp.json()
    return Counter(str(item["event_type"]) for item in resp.json()["items"])


def _claim_via_api(
    h: Any,
    *,
    run_id: RunId,
    host: Any,
    worker: Any,
    idempotency_key: str,
) -> Any:
    return _asgi_request(
        h.asgi,
        "POST",
        "/api/v1/worker/assignments/claim",
        headers={
            "Authorization": f"Bearer {worker.token_secret}",
            "Idempotency-Key": idempotency_key,
        },
        body={
            "workspace_id": str(h.workspace_id),
            "run_id": str(run_id),
            "host_id": str(host.host_id),
            "worker_id": str(worker.worker_id),
            "worker_version": "0.1.0",
            "lease_ttl_seconds": 30,
        },
    )


def test_r1_sigkill_before_seal_holds_and_confirmed_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: SIGKILL before seal_output holds task with RECOVERY_REQUIRED; confirmed stage resumes."""
    # Branch A: SIGKILL before seal_output commits.
    unsealed = tmp_path / "unsealed"
    (unsealed / "repo").mkdir(parents=True)
    h1 = _build_harness()
    host1, worker1 = register(h1)
    run1 = start(h1, example())
    script1 = _write_scenario_stage_script(unsealed, "confirmed")
    env1 = _worker_env(unsealed, worker1)
    proc_ref1: list[subprocess.Popen[str] | None] = [None]

    with monkeypatch.context() as mp:
        killed = _install_sigkill_before_seal(mp, proc_ref1)
        with _live_planner_server(h1.app) as (base1, _):
            cmd1 = _worker_cli_command(base1, h1, host1, worker1, script1)
            first = _run_worker_with_kill_hook(cmd1, unsealed, env1, proc_ref1)
            assert killed and first.returncode == -signal.SIGKILL, (first.stdout, first.stderr)
            assert (unsealed / "trace").read_text().splitlines() == ["prepare_environment", "agent_step"]
            _expire_now(h1)

            with h1.app.uow_factory(
                RequestMeta("verify-r1-unsealed", Surface.TEST, None, h1.clock.now()), readonly=True
            ) as u:
                unit = next(
                    t for t in u.repo(RunTaskRepository).list_for_run(run1) if t.display_key == "P1.1/U1"
                )
                assert unit.status is TaskStatus.BLOCKED
                assert unit.required_host_id == host1.host_id
                assert unit.output_digest is None
                assert unit.current_attempt_id is not None
                attempt = u.repo(AttemptRepository).get(unit.current_attempt_id)
                assert attempt.state is AttemptState.TIMED_OUT
                agent_stage = next(
                    s
                    for s in u.repo(AttemptRepository).list_stages(attempt.id)
                    if s.stage_type == "agent_step"
                )
                assert agent_stage.state is StageState.TIMED_OUT
                assert agent_stage.error_code == "LEASE_LOST"
                assert u.repo(PlanAcceptanceRepository).latest_for_run(run1) is None

            tasks_view = _read_tasks_by_key(h1, run1)
            reason = tasks_view["P1.1/U1"]["blocking_reason"]
            assert reason is not None
            assert reason["code"] == "RECOVERY_REQUIRED"
            assert reason["resolver_role"] == "owner"
            assert reason["action"] == "inspect_and_recover"
            assert reason["stage_id"] == "implement"
            assert reason["stage_type"] == "agent_step"
            assert reason["error_code"] == "LEASE_LOST"

            retry = subprocess.run(
                cmd1, cwd=unsealed, env=env1, capture_output=True, text=True, timeout=15, check=False
            )
            assert retry.returncode == 0, (retry.stdout, retry.stderr)
            assert json.loads(retry.stdout)["result"]["summary"]["assignments_completed"] == 0
            assert (unsealed / "trace").read_text().splitlines() == ["prepare_environment", "agent_step"]

    # Branch B: SIGKILL after seal_output and stage_result confirmation resumes without a new agent_step.
    confirmed = tmp_path / "confirmed"
    (confirmed / "repo").mkdir(parents=True)
    h2 = _build_harness()
    host2, worker2 = register(h2)
    run2 = start(h2, example())
    script2 = _write_scenario_stage_script(confirmed, "confirmed")
    env2 = _worker_env(confirmed, worker2)
    proc_ref2: list[subprocess.Popen[str] | None] = [None]

    with monkeypatch.context() as mp:
        killed2 = _install_sigkill_after_agent_step(mp, proc_ref2)
        with _live_planner_server(h2.app) as (base2, _):
            cmd2 = _worker_cli_command(base2, h2, host2, worker2, script2)
            crashed = _run_worker_with_kill_hook(cmd2, confirmed, env2, proc_ref2)
            assert killed2 and crashed.returncode == -signal.SIGKILL, (crashed.stdout, crashed.stderr)
            _recover_confirmed_agent_step(h2, run2, confirmed)
            for _ in range(3):
                resumed = subprocess.run(
                    cmd2, cwd=confirmed, env=env2, capture_output=True, text=True, timeout=15, check=False
                )
                assert _completed_one_assignment(resumed), (resumed.stdout, resumed.stderr)

    status, _, record = _read_run_state(h2, run2)
    assert status == "completed"
    assert _read_run_scope(h2, run2) == "revision"
    assert record is not None and record.accepted
    trace = (confirmed / "trace").read_text().splitlines()
    assert trace.count("agent_step") == 1
    assert trace == [
        "prepare_environment",
        "agent_step",
        "run_checks",
        "prepare_environment",
        "agent_review",
        "phase_gate",
        "prepare_environment",
        "phase_gate",
    ]


def test_r2_fencing_host_rbac_version_and_idempotency() -> None:
    """R2: Verify host pinning, stale fencing_token, lost-response replay, RBAC, and row_version checks.

    Note: commit 22836476 has no dedicated operator recovery/reconciliation API endpoint yet
    (attempt.recoveries is always []), so live-descendant and missing-worktree reconciliation
    cannot be exercised over HTTP in this revision.
    """
    h = _build_harness()
    host1, worker1 = register(h)
    host2, worker2 = _register_second_worker(h)
    _viewer_id, viewer_token = _add_user(
        h, name="Viewer R2", role=Role.VIEWER, scope_id=ScopeId(h.project_id)
    )
    _maintainer_id, maintainer_token = _add_user(
        h, name="Maintainer R2", role=Role.MAINTAINER, scope_id=ScopeId(h.project_id)
    )
    run_id = start(h, example())

    # Lost response replay on claim creates only one assignment/attempt/event.
    first_claim = _claim_via_api(
        h, run_id=run_id, host=host1, worker=worker1, idempotency_key="r2-claim-1"
    )
    replay_claim = _claim_via_api(
        h, run_id=run_id, host=host1, worker=worker1, idempotency_key="r2-claim-1"
    )
    assert first_claim.status == 200, first_claim.json()
    assert replay_claim.status == 200, replay_claim.json()
    assert replay_claim.headers.get("idempotency-replayed") == "true"
    assert replay_claim.json() == first_claim.json()
    claimed = first_claim.json()
    assignment_id = claimed["assignment_id"]
    attempt_id = claimed["attempt_id"]
    old_token = int(claimed["fencing_token"])

    # Advance through prepare and start agent_step without sealing output, then lose lease.
    now = h.clock.now()
    with h.app.uow_factory(RequestMeta("r2-stage", Surface.TEST, None, now), readonly=False) as u:
        task_id = u.repo(AssignmentRepository).get(UUID(assignment_id)).task_id
        prepare = begin_stage(
            u,
            assignment_id=UUID(assignment_id),
            fencing_token=old_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=h.app.ids,
            now=now,
        )
        record_stage_result(
            u,
            assignment_id=UUID(assignment_id),
            fencing_token=old_token,
            stage_id="prepare",
            stage_execution_id=prepare.id,
            state=StageState.SUCCEEDED,
            outcome_kind="success",
            result_payload={"ok": True},
            now=now,
            ids=h.app.ids,
        )
        decision, rec, _ = advance_task(u, run_id=run_id, task_id=task_id, ids=h.app.ids, now=now)
        assert decision.stage_id == "implement"
        implement = begin_stage(
            u,
            assignment_id=UUID(assignment_id),
            fencing_token=old_token,
            stage_id="implement",
            stage_type="agent_step",
            round_no=1,
            ids=h.app.ids,
            now=now,
            decision_id=rec.id,
        )
        implement_id = implement.id
        u.commit()

    _expire_now(h)

    with h.app.uow_factory(
        RequestMeta("r2-snapshot", Surface.TEST, None, h.clock.now()), readonly=True
    ) as u:
        before_task = u.repo(RunTaskRepository).get(task_id)
        assert before_task.status is TaskStatus.BLOCKED
        assert before_task.required_host_id == host1.host_id
        assert schedule_ready_tasks(u, run_id=run_id, host_id=HostId(host2.host_id)) == ()
        assert before_task.attempt_count == 1
        version_after_expire = before_task.row_version

    # Foreign host cannot claim work pinned to host1.
    foreign_claim = _claim_via_api(
        h, run_id=run_id, host=host2, worker=worker2, idempotency_key="r2-foreign-claim"
    )
    assert foreign_claim.status == 200, foreign_claim.json()
    assert foreign_claim.json() == {"outcome": "nothing_to_claim"}

    # Stale fencing_token is rejected across worker mutation routes without changing state.
    worker_headers = {"Authorization": f"Bearer {worker1.token_secret}"}
    minimal_manifest = {
        "algorithm": "skm-output-v2",
        "mounts": [
            {
                "mount": "main",
                "repository_id": "01900000-0000-7000-8000-000000000022",
                "object_format": "sha1",
                "base_commit": "0" * 40,
                "head_commit": "1" * 40,
                "tree_sha": "2" * 40,
            }
        ],
        "changed_paths": [],
    }
    stale_calls = [
        (
            f"/api/v1/worker/assignments/{assignment_id}/heartbeat",
            {"fencing_token": old_token, "lease_ttl_seconds": 30},
        ),
        (
            f"/api/v1/worker/assignments/{assignment_id}/outputs",
            {
                "fencing_token": old_token,
                "stage_record_id": str(implement_id),
                "source": "executor",
                "manifest": minimal_manifest,
            },
        ),
        (
            f"/api/v1/worker/assignments/{assignment_id}/release",
            {"fencing_token": old_token},
        ),
        (
            f"/api/v1/worker/assignments/{assignment_id}/failure",
            {
                "claim": {
                    "assignment_id": assignment_id,
                    "attempt_id": attempt_id,
                    "worker_id": str(worker1.worker_id),
                    "fencing_token": old_token,
                },
                "error_class": "runtime_crash",
                "detail": "stale worker report",
                "worktree_dirty": True,
            },
        ),
    ]
    for path, body in stale_calls:
        resp = _asgi_request(h.asgi, "POST", path, headers=worker_headers, body=body)
        assert resp.status == 409, (path, resp.status, resp.json())
        assert resp.json()["code"] == "LEASE_LOST", (path, resp.json())

    with h.app.uow_factory(
        RequestMeta("r2-verify-unchanged", Surface.TEST, None, h.clock.now()), readonly=True
    ) as u:
        after_task = u.repo(RunTaskRepository).get(task_id)
        assert after_task.row_version == version_after_expire
        assert after_task.attempt_count == 1

    counts = _read_timeline_counts(h, run_id)
    assert counts["urn:planner:execution:event:task-assigned:v1"] == 1
    assert counts["urn:planner:execution:event:lease-expired:v1"] == 1

    # Attempt detail exposes recoveries list (currently empty without dedicated recover API).
    attempt_resp = _asgi_request(
        h.asgi,
        "GET",
        f"/api/v1/attempts/{attempt_id}",
        headers={"Authorization": f"Bearer {h.owner_token}"},
    )
    assert attempt_resp.status == 200, attempt_resp.json()
    assert attempt_resp.json()["recoveries"] == []

    # Operator API RBAC + If-Match row_version race + Idempotency-Key replay.
    viewer_resp = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/runs/{run_id}/pause",
        headers={"Authorization": f"Bearer {viewer_token}"},
        body={"reason": "unauthorized"},
    )
    assert viewer_resp.status == 403, viewer_resp.json()
    assert viewer_resp.json()["code"] == "FORBIDDEN"

    run_get = _asgi_request(
        h.asgi,
        "GET",
        f"/api/v1/runs/{run_id}",
        headers={"Authorization": f"Bearer {h.owner_token}"},
    )
    assert run_get.status == 200, run_get.json()
    initial_version = int(run_get.json()["row_version"])
    etag = run_get.headers["etag"]
    assert etag == encode_etag(initial_version)

    both_ready = Barrier(2, timeout=10)
    operators = [
        ("owner", h.owner_token, "r2-pause-owner"),
        ("maintainer", maintainer_token, "r2-pause-maintainer"),
    ]

    def pause_as(entry: tuple[str, str, str]) -> tuple[str, str, int, dict[str, Any]]:
        name, token, idem = entry
        both_ready.wait()
        resp = _asgi_request(
            h.asgi,
            "POST",
            f"/api/v1/runs/{run_id}/pause",
            headers={
                "Authorization": f"Bearer {token}",
                "If-Match": etag,
                "Idempotency-Key": idem,
            },
            body={"reason": f"pause by {name}"},
        )
        return name, token, resp.status, resp.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(pause_as, operators))

    assert sorted(status for _, _, status, _ in outcomes) == [200, 409], outcomes
    winner_name, winner_token, _, winner_body = next(o for o in outcomes if o[2] == 200)
    loser_body = next(o[3] for o in outcomes if o[2] == 409)
    assert loser_body["code"] == "VERSION_CONFLICT"
    assert winner_body["status"] == "paused"
    assert winner_body["row_version"] == initial_version + 1

    # Replaying winner with same Idempotency-Key returns cached result with no version bump.
    replay_pause = _asgi_request(
        h.asgi,
        "POST",
        f"/api/v1/runs/{run_id}/pause",
        headers={
            "Authorization": f"Bearer {winner_token}",
            "If-Match": etag,
            "Idempotency-Key": f"r2-pause-{winner_name}",
        },
        body={"reason": f"pause by {winner_name}"},
    )
    assert replay_pause.status == 200, replay_pause.json()
    assert replay_pause.headers.get("idempotency-replayed") == "true"
    assert replay_pause.json() == winner_body


def test_r3_independent_item_completes_while_conflicting_path_held() -> None:
    """R3: P1.3 completes while P1.1 holds src/shared.py (blocking P1.2); verify counts, reason, owner."""
    h = _build_harness()
    host, worker = register(h)
    run_id = start(h, _three_item_conflict_spec())
    now = h.clock.now()

    # Claim P1.1 and lose lease during unsealed agent_step on src/shared.py.
    with h.app.uow_factory(RequestMeta("r3-hold-p11", Surface.TEST, None, now), readonly=False) as u:
        first_ready = schedule_ready_tasks(u, run_id=run_id, host_id=host.host_id, now=now)
        p11_id = first_ready[0]
        assert u.repo(RunTaskRepository).get(p11_id).display_key == "P1.1"
        a1, _, _, _ = claim_assignment(
            u,
            run_id=run_id,
            task_id=p11_id,
            host_id=host.host_id,
            worker_id=worker.worker_id,
            ids=h.app.ids,
            now=now,
            lease_ttl_seconds=30,
        )
        for stage_type in ("prepare_environment", "agent_step"):
            dec, rec, _ = advance_task(u, run_id=run_id, task_id=p11_id, ids=h.app.ids, now=now)
            assert dec.stage_id is not None
            stage = begin_stage(
                u,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id=dec.stage_id,
                stage_type=stage_type,
                round_no=dec.round_no or 1,
                ids=h.app.ids,
                now=now,
                decision_id=rec.id,
            )
            if stage_type == "agent_step":
                break
            record_stage_result(
                u,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id=dec.stage_id,
                stage_execution_id=stage.id,
                state=StageState.SUCCEEDED,
                outcome_kind="success",
                result_payload={"ok": True},
                now=now,
                ids=h.app.ids,
            )
        u.commit()

    h.clock.advance(timedelta(seconds=31))
    now = h.clock.now()
    with h.app.uow_factory(RequestMeta("r3-expire", Surface.TEST, None, now), readonly=False) as u:
        assert expire_leases(u, now=now) == 1
        assert expire_leases(u, now=now) == 0
        u.commit()

    # Only independent P1.3 is selectable; P1.2 is held by P1.1's write scope (main:src/shared.py).
    with h.app.uow_factory(RequestMeta("r3-run-p13", Surface.TEST, None, now), readonly=False) as u:
        ready = schedule_ready_tasks(u, run_id=run_id, host_id=host.host_id, now=now)
        assert [u.repo(RunTaskRepository).get(tid).display_key for tid in ready] == ["P1.3"]
        p13_id = ready[0]
        a3, _, _, _ = claim_assignment(
            u,
            run_id=run_id,
            task_id=p13_id,
            host_id=host.host_id,
            worker_id=worker.worker_id,
            ids=h.app.ids,
            now=now,
        )
        for stage_type in ("prepare_environment", "agent_step", "run_checks"):
            dec, rec, _ = advance_task(u, run_id=run_id, task_id=p13_id, ids=h.app.ids, now=now)
            assert dec.stage_id is not None
            stage = begin_stage(
                u,
                assignment_id=a3.id,
                fencing_token=a3.fencing_token,
                stage_id=dec.stage_id,
                stage_type=stage_type,
                round_no=dec.round_no or 1,
                ids=h.app.ids,
                now=now,
                decision_id=rec.id,
            )
            payload: dict[str, Any] = {"ok": True}
            digest: str | None = None
            if stage_type == "agent_step":
                digest = "sha256:" + "b" * 64
                payload = {"session_ref": "author-p13"}
            elif stage_type == "run_checks":
                payload = {
                    "checks": [
                        {
                            "check_key": "P1.3:V1",
                            "check_execution_id": str(uuid5(stage.id, "P1.3:V1")),
                            "outcome": "passed",
                        }
                    ]
                }
            record_stage_result(
                u,
                assignment_id=a3.id,
                fencing_token=a3.fencing_token,
                stage_id=dec.stage_id,
                stage_execution_id=stage.id,
                state=StageState.SUCCEEDED,
                outcome_kind="success",
                output_digest=digest,
                result_payload=payload,
                now=now,
                ids=h.app.ids,
            )
        final_dec, _, final_p13 = advance_task(u, run_id=run_id, task_id=p13_id, ids=h.app.ids, now=now)
        assert final_dec.action == "accept"
        assert final_p13.status is TaskStatus.ACCEPTED
        assert schedule_ready_tasks(u, run_id=run_id, host_id=host.host_id, now=now) == ()
        u.commit()

    # Check task views, blocking reason, owner action, and record counts.
    tasks = _read_tasks_by_key(h, run_id)
    assert tasks["P1.1"]["status"] == "blocked"
    assert tasks["P1.1"]["required_host_id"] == str(host.host_id)
    assert len(tasks["P1.1"]["attempts"]) == 1
    assert tasks["P1.1"]["attempts"][0]["state"] == "timed_out"
    reason = tasks["P1.1"]["blocking_reason"]
    assert reason["code"] == "RECOVERY_REQUIRED"
    assert reason["resolver_role"] == "owner"
    assert reason["action"] == "inspect_and_recover"
    assert reason["stage_id"] == "implement"
    assert reason["stage_type"] == "agent_step"
    assert reason["error_code"] == "LEASE_LOST"

    assert tasks["P1.2"]["status"] == "ready"
    assert tasks["P1.2"]["attempts"] == []
    assert tasks["P1.2"]["blocking_reason"] is None

    assert tasks["P1.3"]["status"] == "accepted"
    assert len(tasks["P1.3"]["attempts"]) == 1
    assert tasks["P1.3"]["attempts"][0]["state"] == "succeeded"
    assert tasks["P1.3"]["blocking_reason"] is None

    with h.app.uow_factory(RequestMeta("r3-verify-records", Surface.TEST, None, now), readonly=True) as u:
        assert u.repo(RunRepository).get(run_id).status is RunStatus.RUNNING
        assert u.repo(PlanAcceptanceRepository).latest_for_run(run_id) is None
        checks = u.repo(CheckExecutionRepository).list_for_run(run_id)
        assert len(checks) == 1
        assert checks[0].check_key == "P1.3:V1"
        assert checks[0].outcome == "passed"

    # Verify exact run timeline event counts.
    counts = _read_timeline_counts(h, run_id)
    assert counts["urn:planner:execution:event:run-started:v1"] == 1
    assert counts["urn:planner:execution:event:task-assigned:v1"] == 2
    assert counts["urn:planner:execution:event:stage-started:v1"] == 5
    assert counts["urn:planner:execution:event:stage-result-recorded:v1"] == 4
    assert counts["urn:planner:execution:event:task-advanced:v1"] == 6
    assert counts["urn:planner:execution:event:lease-expired:v1"] == 1
    assert counts["urn:planner:execution:event:plan-accepted:v1"] == 0
