"""Loopback planner API + real orch worker + deterministic stages, without a model."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

import pytest
from tests.integration.test_cross_product_compat_smoke import _discover_orch_binary, _live_planner_server
from tests.integration.test_hotfix_r1_fixes import _asgi_request, _build_harness, _publish_spec

from planner.kernel.ids import RunId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution.ports import PlanAcceptanceRepository
from planner.modules.execution.public import ReviewRepository, RunRepository, RunTaskRepository
from planner.sdk import RegisterHost, RegisterWorker


def start(h: Any, doc: dict[str, Any], selection: dict[str, Any] | None = None) -> RunId:
    pid, rev = _publish_spec(h, title="Real worker", spec_doc=doc)
    headers = {"Authorization": f"Bearer {h.owner_token}"}
    path = f"/api/v1/plans/{pid}"
    body = {"selection": selection} if selection else {}
    report = _asgi_request(
        h.asgi, "POST", f"{path}/revisions/{rev}/readiness", headers=headers, body=body
    ).json()
    assert report["status"] in {"ready", "ready_with_advisories"}, report
    request = dict(body, revision_id=str(rev), readiness_report_id=report["report_id"])
    response = _asgi_request(h.asgi, "POST", path + "/runs", headers=headers, body=request)
    assert response.status == 201, response.json()
    return RunId(UUID(response.json()["run_id"]))


def register(h: Any) -> Any:
    client = h.app.client(actor=h.owner_actor, surface=Surface.CLI)
    host = client.dispatch(
        RegisterHost.from_json({"name": "host", "platform": {"os": "linux", "arch": "x86_64"}})
    )
    worker = client.dispatch(
        RegisterWorker.from_json(
            {
                "workspace_id": str(h.workspace_id),
                "host_id": str(host.host_id),
                "display_name": "pilot",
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


def example() -> dict[str, Any]:
    return json.loads((Path(__file__).parents[2] / "docs/examples/retry.json").read_text())


@pytest.mark.parametrize("partial", [False, True])
def test_reviewed_plan_real_worker(tmp_path: Path, partial: bool) -> None:
    h = _build_harness()
    host, worker = register(h)
    doc = example()
    run_id = start(h, doc, {"task_keys": ["P1.1#gate"]} if partial else None)
    (tmp_path / "repo").mkdir()
    script = tmp_path / "stage.py"
    script.write_text("""
import base64, json, os, re, subprocess, sys
from pathlib import Path
root=Path(__file__).parent
repo=root/"repo"
def git(*args):
    return subprocess.check_output(["git","-c","user.name=pilot","-c","user.email=pilot@example.test",
        *args],cwd=repo,text=True).strip()
kind=os.environ["ORCH_STAGE_TYPE"]
with (root/"trace").open("a") as out:
    print(kind,file=out)
r={"outcome_kind":"success","outcome":{}}
if kind=="prepare_environment":
    r["outcome"]={"environment_id":"01900000-0000-7000-8000-000000000042","kind":"git_worktree"}
elif kind=="agent_step":
    r["outcome"]={"step_id":os.environ["ORCH_STEP_ID"],"session_ref":"author","role_result":{"summary":"implemented"}}
    git("init","-q")
    git("commit","-qm","base","--allow-empty")
    files={"src/importer.py":"def put(store, key): return store.setdefault(key, len(store))",
           "tests/test_importer.py":"from src.importer import put"+chr(10)+
           "def test_retry(): d={}; assert put(d,1)==put(d,1)!=put(d,2); assert len(d)==2"}
    for path,text in files.items():
        (repo/path).parent.mkdir(exist_ok=True)
        (repo/path).write_text(text+chr(10))
    git("add",*files)
    git("commit","-qm","implementation")
    mount={"mount":"main","repository_id":"01900000-0000-7000-8000-000000000022","object_format":"sha1",
      "base_commit":git("rev-parse","HEAD^"),"head_commit":git("rev-parse","HEAD"),
      "tree_sha":git("rev-parse","HEAD^{tree}")}
    paths=[{"mount":"main","path_bytes":base64.urlsafe_b64encode(path.encode()).decode().rstrip("="),
        "fingerprint":"100644 "+git("rev-parse","HEAD:"+path)} for path in files]
    manifest={"algorithm":"skm-output-v2","mounts":[mount],"changed_paths":paths}
    import hashlib
    rows=[[p["path_bytes"],p["fingerprint"]] for p in paths]
    tree_input=json.dumps(["skm-output-v2",[[*mount.values(),rows]]],separators=(",",":")).encode()
    manifest["tree_digest"]="sha256:"+hashlib.sha256(tree_input).hexdigest()
    r["output_manifest"]=manifest
elif kind=="run_checks":
    checks=json.loads(Path(os.environ["ORCH_STAGE_CHECKS_PATH"]).read_text())
    results=[]
    for c in checks:
        args=c["definition"]["argv"]
        assert args==["python","-m","pytest","-q","tests/test_importer.py"]
        proc=subprocess.run([sys.executable,*args[1:]],cwd=repo,capture_output=True,timeout=8)
        (root/"evidence").write_bytes(proc.stdout+proc.stderr)
        results.append({"check_spec_id":c["check_spec_id"],"check_execution_id":c["check_execution_id"],
            "state":"passed" if proc.returncode==0 else "failed","exit_code":proc.returncode})
    r["outcome"]={"round_no":1,"results":results}
elif kind=="agent_review":
    prompt=Path(os.environ["ORCH_PROMPT_PATH"]).read_text()
    (root/"review").write_text(prompt)
    digest=re.search("Review target: (sha256:[a-f0-9]{64})",prompt)
    assert git("rev-parse","HEAD") in prompt
    r={"outcome_kind":"verdict_green","outcome":{"review_id":os.environ["ORCH_STEP_ID"],
        "verdict":"green","session_ref":"review",
        "freshness":{"tree_digest":digest.group(1) if digest else ""},"findings":[]}}
elif kind=="phase_gate":
    r={"outcome_kind":"accepted","outcome":{"accepted":True,"basis":{"satisfied_criteria":["AC1"]}}}
else:
    raise ValueError(kind)
Path(os.environ["ORCH_STAGE_RESULT_PATH"]).write_text(json.dumps(r))
""")
    with _live_planner_server(h.app) as (base, _):
        for _n in range(2 if partial else 3):
            r = subprocess.run(
                [
                    str(_discover_orch_binary()),
                    "--json",
                    "worker",
                    "run",
                    "--once",
                    "--server",
                    base,
                    "--workspace-id",
                    str(h.workspace_id),
                    "--worker-id",
                    str(worker.worker_id),
                    "--host-id",
                    str(host.host_id),
                    "--runtime",
                    "fake",
                    "--isolation-profile",
                    "worktree",
                    "--stage-command",
                    sys.executable,
                    str(script),
                ],
                cwd=tmp_path,
                env={
                    "HOME": str(tmp_path),
                    "PATH": os.environ["PATH"],
                    "TMPDIR": str(tmp_path),
                    "ORCH_WORKER_TOKEN": str(worker.token_secret),
                },
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            with h.app.uow_factory(
                RequestMeta("verify", Surface.TEST, None, h.clock.now()), readonly=True
            ) as u:
                tasks = u.repo(RunTaskRepository).list_for_run(run_id)
                state = [(t.display_key, t.status.value, t.review_rounds) for t in tasks]
                status = u.repo(RunRepository).get(run_id).status.value
                reviews = u.repo(ReviewRepository).list_for_run(run_id)
                record = u.repo(PlanAcceptanceRepository).latest_for_run(run_id)
            trace = (tmp_path / "trace").read_text() if (tmp_path / "trace").exists() else ""
            assert r.returncode == 0, (r.stdout, r.stderr, state, trace)
            assert json.loads(r.stdout)["result"]["summary"]["assignments_completed"] == 1, (
                r.stdout,
                r.stderr,
                state,
                trace,
            )
    assert "1 passed" in (tmp_path / "evidence").read_text()
    assert status == "completed", (state, trace)
    assert (record is None) == partial
    assert len(reviews) == 1
    assert reviews[0].tree_digest == next(t.output_digest for t in tasks if t.display_key == "P1.1/U1")
    assert trace.splitlines() == [
        "prepare_environment",
        "agent_step",
        "run_checks",
        "prepare_environment",
        "agent_review",
        "phase_gate",
    ] + ([] if partial else ["prepare_environment", "phase_gate"])
    assert "Independent read-only review" in (tmp_path / "review").read_text()


@pytest.mark.parametrize("cut", ["sealed", "writing", "waiting", "manual", "cancelled", "shared"])
def test_worker_lease_recovery(cut: str) -> None:
    from dataclasses import replace
    from datetime import timedelta

    from tests.integration.test_hotfix_r1_fixes import _two_task_spec

    from planner.kernel.errors import Conflict
    from planner.kernel.ids import HostId
    from planner.modules.execution.public import (
        StageState,
        TaskStatus,
        advance_task,
        begin_stage,
        claim_assignment,
        expire_leases,
        heartbeat_assignment,
        record_stage_result,
        schedule_ready_tasks,
    )

    h = _build_harness()
    host, worker = register(h)
    doc = example() if cut in {"sealed", "writing"} else _two_task_spec()
    if not doc.get("units"):
        for item, name in zip(doc["items"], ["one", "one" if cut == "shared" else "two"], strict=True):
            item["change_hints"] = [{"mount": "main", "pattern": f"src/{name}.py", "change": "modify"}]
            item["scope"]["include"] = [f"main:src/{name}.py"]
    run_id = start(h, doc)
    status = TaskStatus.READY
    digest = None
    with h.app.uow_factory(RequestMeta("claim", Surface.TEST, None, h.clock.now()), readonly=False) as u:
        tid = schedule_ready_tasks(u, run_id=run_id)[0]
        opts = {
            "run_id": run_id,
            "task_id": tid,
            "host_id": host.host_id,
            "worker_id": worker.worker_id,
            "ids": h.app.ids,
        }
        a, _, attempt, task = claim_assignment(u, **opts, now=h.clock.now(), lease_ttl_seconds=30)
        if cut in {"sealed", "writing"}:
            for stage_type in ("prepare_environment", "agent_step"):
                decision, rec, _ = advance_task(
                    u, run_id=run_id, task_id=tid, ids=h.app.ids, now=h.clock.now()
                )
                assert decision.stage_id
                stage = begin_stage(
                    u,
                    assignment_id=a.id,
                    fencing_token=a.fencing_token,
                    stage_id=decision.stage_id,
                    stage_type=stage_type,
                    round_no=1,
                    ids=h.app.ids,
                    now=h.clock.now(),
                    decision_id=rec.id,
                )
                if cut == "writing" and stage_type == "agent_step":
                    break
                digest = "sha256:" + "a" * 64 if stage_type == "agent_step" else None
                record_stage_result(
                    u,
                    assignment_id=a.id,
                    fencing_token=a.fencing_token,
                    stage_id=decision.stage_id,
                    stage_execution_id=stage.id,
                    round_no=1,
                    state=StageState.SUCCEEDED,
                    now=h.clock.now(),
                    result_payload={
                        "session_ref": "author",
                        "sealed_outputs": [{"stage_record_id": str(stage.id), "manifest_digest": digest}],
                    }
                    if digest
                    else {"ok": True},
                    output_digest=digest,
                )
        else:
            status = {
                "manual": TaskStatus.MANUAL_PENDING,
                "waiting": TaskStatus.AWAITING_DECISION,
                "shared": TaskStatus.AWAITING_DECISION,
                "cancelled": TaskStatus.CANCELLED,
            }[cut]
            u.repo(RunTaskRepository).save(
                replace(task, status=status, row_version=task.row_version + 1),
                expected_version=task.row_version,
            )
        u.commit()
    h.clock.advance(timedelta(seconds=31))
    with h.app.uow_factory(RequestMeta("lease lost", Surface.TEST, None, h.clock.now()), readonly=False) as u:
        assert expire_leases(u, now=h.clock.now()) == 1
        assert expire_leases(u, now=h.clock.now()) == 0
        u.commit()
    with h.app.uow_factory(RequestMeta("recover", Surface.TEST, None, h.clock.now()), readonly=False) as u:
        with pytest.raises(Conflict):
            heartbeat_assignment(u, assignment_id=a.id, fencing_token=a.fencing_token, now=h.clock.now())
        recovered = u.repo(RunTaskRepository).get(tid)
        ready = schedule_ready_tasks(u, run_id=run_id, host_id=host.host_id)
        if cut == "sealed":
            assert tid in ready
            assert tid not in schedule_ready_tasks(u, run_id=run_id, host_id=HostId(uuid4()))
            new, _, resumed, _ = claim_assignment(u, **opts, now=h.clock.now())
            assert new.fencing_token > a.fencing_token
            assert resumed.id == attempt.id
            assert recovered.output_digest == digest
            decision, _, _ = advance_task(u, run_id=run_id, task_id=tid, ids=h.app.ids, now=h.clock.now())
            assert decision.stage_id == "checks"
        elif cut == "writing":
            assert recovered.status is TaskStatus.BLOCKED
            assert tid not in ready
        else:
            assert recovered.status == status
            assert tid not in ready
            assert [u.repo(RunTaskRepository).get(t).display_key for t in ready] == (
                [] if cut == "shared" else ["P1.2"]
            )
        u.commit()


def test_concurrent_runs_reserve_a_write_scope_once() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from planner.kernel.errors import PreconditionFailed
    from planner.modules.execution.public import claim_assignment, schedule_ready_tasks

    h = _build_harness()
    host, worker = register(h)
    runs = [start(h, example()), start(h, example())]
    with h.app.uow_factory(RequestMeta("preview", Surface.TEST, None, h.clock.now()), readonly=True) as u:
        selected = {rid: schedule_ready_tasks(u, run_id=rid)[0] for rid in runs}
    both_ready = Barrier(2, timeout=10)

    def compete(rid: RunId) -> bool:
        both_ready.wait()
        with h.app.uow_factory(RequestMeta(str(rid), Surface.TEST, None, h.clock.now()), readonly=False) as u:
            try:
                claim_assignment(
                    u,
                    run_id=rid,
                    task_id=selected[rid],
                    host_id=host.host_id,
                    worker_id=worker.worker_id,
                    ids=h.app.ids,
                    now=h.clock.now(),
                )
            except PreconditionFailed as exc:
                if "not selectable" not in str(exc):
                    raise
                return False
            u.commit()
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compete, runs)) == [False, True]


@pytest.mark.parametrize("reason", ["same_session", "stale", "blocking"])
def test_invalid_review_proof(reason: str) -> None:
    from planner.entrypoints.api.routes.worker import _ReviewTarget, _validate_review
    from planner.kernel.errors import PreconditionFailed

    target = _ReviewTarget("sha256:" + "a" * 64, [], frozenset({"author"}))
    payload = {
        "freshness": {"tree_digest": "sha256:" + "b" * 64 if reason == "stale" else target.digest},
        "session_ref": "author" if reason == "same_session" else "reviewer",
        "findings": [{"severity": "major"}] if reason == "blocking" else [],
        "verdict": "green",
    }
    with pytest.raises(PreconditionFailed):
        _validate_review(payload, target)


@pytest.mark.parametrize("reason", ["missing", "duplicate", "other", "stale", "exit", "changed", "unknown"])
def test_worker_rejects_unbound_check_results(reason: str) -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from planner.entrypoints.api.routes.worker import _bind_worker_checks
    from planner.kernel.errors import PreconditionFailed, ValidationFailed
    from planner.kernel.ids import AttemptId, TaskId
    from planner.modules.execution.public import AttemptStage, StageState

    stage = AttemptStage(
        id=uuid4(),
        run_id=RunId(uuid4()),
        task_id=TaskId(uuid4()),
        attempt_id=AttemptId(uuid4()),
        stage_id="checks",
        stage_type="run_checks",
        round_no=2,
        state=StageState.RUNNING,
        fencing_token=1,
        started_at=datetime.now(UTC),
    )
    prepared = [{"check_key": "P1.1:V1", "check_execution_id": str(uuid4()), "check_spec_id": str(uuid4())}]
    row = {**prepared[0], "state": "passed", "exit_code": 0}
    if reason == "other":
        row["check_spec_id"] = str(uuid4())
    if reason == "unknown":
        row["check_execution_id"] = str(uuid4())
    if reason == "exit":
        row["exit_code"] = 1
    results = [] if reason == "missing" else [row, row] if reason == "duplicate" else [row]
    body = {
        "results": results,
        "round_no": 1 if reason == "stale" else 2,
        "tree_changed": reason == "changed",
    }
    expected = PreconditionFailed if reason in {"missing", "changed", "exit"} else ValidationFailed
    with pytest.raises(expected):
        _bind_worker_checks(body, stage, prepared)


def test_planned_paths_and_proof_before_recovery() -> None:
    import base64
    from dataclasses import replace

    from planner.entrypoints.api.routes.worker import _validate_plan_paths
    from planner.kernel.errors import PreconditionFailed
    from planner.modules.execution.public import ExecutionBundleRepository

    h = _build_harness()
    doc = example()
    doc["items"][0]["scope"]["exclude"] = ["main:src/secret.py"]
    doc["units"][0]["write_scope"][0]["pattern"] = "src/**"
    run_id = start(h, doc)
    with h.app.uow_factory(RequestMeta("scope", Surface.TEST, None, h.clock.now()), readonly=True) as u:
        bundle = u.repo(ExecutionBundleRepository).get(run_id)
        task = next(t for t in u.repo(RunTaskRepository).list_for_run(run_id) if t.display_key == "P1.1/U1")

    def manifest(name: str, mount: str = "main") -> dict[str, Any]:
        path = base64.urlsafe_b64encode(name.encode()).decode().rstrip("=")
        return {"changed_paths": [{"mount": mount, "path_bytes": path}]}

    _validate_plan_paths(task, bundle, manifest("src/importer.py"))
    for entry in [manifest("src/secret.py"), manifest("out.py"), manifest("src/importer.py", "other")]:
        with pytest.raises(PreconditionFailed):
            _validate_plan_paths(task, bundle, entry)
    with pytest.raises(PreconditionFailed):
        _validate_plan_paths(replace(task, work_kind="research"), bundle, manifest("src/importer.py"))


def _git_bin() -> str:
    git = shutil.which("git")
    assert git is not None
    return git


def _write_scenario_stage_script(tmp_path: Path, mode: str) -> Path:
    script = tmp_path / "stage.py"
    agent_pre_add = ""
    add_args = "*files"
    agent_post_manifest = ""
    dirty_inject = ""
    review_assert = '    assert git("rev-parse","HEAD") in prompt'
    if mode == "resume_edit":
        agent_pre_add = (
            '    (root/"corrected").write_bytes((repo/"src/importer.py").read_bytes())\n'
            '    (repo/"src/importer.py").write_text("def put(store, key): return len(store)\\n")\n'
        )
    elif mode == "omitted":
        agent_pre_add = '    (repo/"extra.txt").write_text("extra")\n'
        add_args = '*files,"extra.txt"'
    elif mode == "dirty":
        dirty_inject = '    (repo/"extra.txt").write_text("extra")\n'
    elif mode == "drift":
        agent_post_manifest = (
            '    (repo/"extra.txt").write_text("extra")\n'
            '    git("add","extra.txt")\n'
            '    git("commit","-qm","later")\n'
        )
        review_assert = (
            '    assert git("rev-parse","HEAD^") in prompt and git("rev-parse","HEAD") not in prompt'
        )
    script.write_text(f"""
import base64, hashlib, json, os, re, subprocess, sys
from pathlib import Path
root=Path(__file__).parent
repo=root/"repo"
def git(*args):
    return subprocess.check_output(["git","-c","user.name=pilot","-c","user.email=pilot@example.test",
        *args],cwd=repo,text=True).strip()
kind=os.environ["ORCH_STAGE_TYPE"]
with (root/"trace").open("a") as out:
    print(kind,file=out)
r={{"outcome_kind":"success","outcome":{{}}}}
if kind=="prepare_environment":
    r["outcome"]={{"environment_id":"01900000-0000-7000-8000-000000000042","kind":"git_worktree"}}
elif kind=="agent_step":
    r["outcome"]={{
        "step_id":os.environ["ORCH_STEP_ID"],
        "session_ref":"author",
        "role_result":{{"summary":"implemented"}},
    }}
    git("init","-q")
    git("commit","-qm","base","--allow-empty")
    files={{"src/importer.py":"def put(store, key): return store.setdefault(key, len(store))",
           "tests/test_importer.py":"from src.importer import put"+chr(10)+
           "def test_retry(): d={{}}; assert put(d,1)==put(d,1)!=put(d,2); assert len(d)==2"}}
    for path,text in files.items():
        (repo/path).parent.mkdir(exist_ok=True)
        (repo/path).write_text(text+chr(10))
{agent_pre_add}    git("add",{add_args})
    git("commit","-qm","implementation")
    mount={{"mount":"main","repository_id":"01900000-0000-7000-8000-000000000022","object_format":"sha1",
      "base_commit":git("rev-parse","HEAD^"),"head_commit":git("rev-parse","HEAD"),
      "tree_sha":git("rev-parse","HEAD^{{tree}}")}}
    paths=[{{"mount":"main","path_bytes":base64.urlsafe_b64encode(path.encode()).decode().rstrip("="),
        "fingerprint":"100644 "+git("rev-parse","HEAD:"+path)}} for path in files]
    manifest={{"algorithm":"skm-output-v2","mounts":[mount],"changed_paths":paths}}
    rows=[[p["path_bytes"],p["fingerprint"]] for p in paths]
    tree_input=json.dumps(["skm-output-v2",[[*mount.values(),rows]]],separators=(",",":")).encode()
    manifest["tree_digest"]="sha256:"+hashlib.sha256(tree_input).hexdigest()
    r["output_manifest"]=manifest
{agent_post_manifest}elif kind=="run_checks":
    checks=json.loads(Path(os.environ["ORCH_STAGE_CHECKS_PATH"]).read_text())
    results=[]
    for c in checks:
        args=c["definition"]["argv"]
        assert args==["python","-m","pytest","-q","tests/test_importer.py"]
        proc=subprocess.run([sys.executable,*args[1:]],cwd=repo,capture_output=True,timeout=8)
        (root/"evidence").write_bytes(proc.stdout+proc.stderr)
        results.append({{"check_spec_id":c["check_spec_id"],"check_execution_id":c["check_execution_id"],
            "state":"passed" if proc.returncode==0 else "failed","exit_code":proc.returncode}})
{dirty_inject}    r["outcome"]={{"round_no":1,"results":results}}
elif kind=="agent_review":
    prompt=Path(os.environ["ORCH_PROMPT_PATH"]).read_text()
    (root/"review").write_text(prompt)
    digest=re.search("Review target: (sha256:[a-f0-9]{{64}})",prompt)
{review_assert}
    r={{"outcome_kind":"verdict_green","outcome":{{"review_id":os.environ["ORCH_STEP_ID"],
        "verdict":"green","session_ref":"review",
        "freshness":{{"tree_digest":digest.group(1) if digest else ""}},"findings":[]}}}}
elif kind=="phase_gate":
    r={{"outcome_kind":"accepted","outcome":{{"accepted":True,"basis":{{"satisfied_criteria":["AC1"]}}}}}}
else:
    raise ValueError(kind)
Path(os.environ["ORCH_STAGE_RESULT_PATH"]).write_text(json.dumps(r))
""")
    return script


def _worker_cli_command(base: str, h: Any, host: Any, worker: Any, script: Path) -> list[str]:
    return [
        str(_discover_orch_binary()),
        "--json",
        "worker",
        "run",
        "--once",
        "--server",
        base,
        "--workspace-id",
        str(h.workspace_id),
        "--worker-id",
        str(worker.worker_id),
        "--host-id",
        str(host.host_id),
        "--runtime",
        "fake",
        "--isolation-profile",
        "worktree",
        "--stage-command",
        sys.executable,
        str(script),
    ]


def _worker_env(tmp_path: Path, worker: Any) -> dict[str, str]:
    return {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "TMPDIR": str(tmp_path),
        "ORCH_WORKER_TOKEN": str(worker.token_secret),
    }


def _completed_one_assignment(result: subprocess.CompletedProcess[str]) -> bool:
    if result.returncode != 0 or not result.stdout.strip():
        return False
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    result_obj = payload.get("result")
    summary = result_obj.get("summary") if isinstance(result_obj, dict) else None
    return isinstance(summary, dict) and summary.get("assignments_completed") == 1


def _run_worker_with_kill_hook(
    cmd: list[str],
    tmp_path: Path,
    env: dict[str, str],
    proc_ref: list[subprocess.Popen[str] | None],
) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(
        cmd,
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        proc_ref[0] = proc
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        finally:
            proc_ref[0] = None
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _install_sigkill_after_agent_step(
    monkeypatch: pytest.MonkeyPatch,
    proc_ref: list[subprocess.Popen[str] | None],
) -> list[bool]:
    from planner.entrypoints.api.routes import worker as worker_routes

    orig_seal, orig_result = worker_routes._seal_output, worker_routes._stage_result
    published = False
    killed: list[bool] = []

    async def publish(*args: Any, **kwargs: Any) -> Any:
        nonlocal published
        response = await orig_seal(*args, **kwargs)
        assert 200 <= response.status_code < 300
        published = True
        return response

    async def confirm(*args: Any, **kwargs: Any) -> Any:
        response = await orig_result(*args, **kwargs)
        proc = proc_ref[0]
        if published and proc is not None and proc.poll() is None and not killed:
            assert 200 <= response.status_code < 300
            proc.kill()
            killed.append(True)
        return response

    monkeypatch.setattr(worker_routes, "_seal_output", publish)
    monkeypatch.setattr(worker_routes, "_stage_result", confirm)
    return killed


def _recover_confirmed_agent_step(h: Any, run_id: RunId, tmp_path: Path) -> str:
    from datetime import UTC, datetime, timedelta

    from planner.modules.execution.public import AttemptRepository, expire_leases

    assert (tmp_path / "trace").read_text().splitlines() == ["prepare_environment", "agent_step"]
    cut = max(h.clock.now(), h.app.clock.now(), datetime.now(UTC)) + timedelta(hours=1)
    with h.app.uow_factory(RequestMeta("cut", Surface.TEST, None, h.clock.now()), readonly=False) as u:
        assert expire_leases(u, now=cut) == 1
        assert expire_leases(u, now=cut) == 0
        task = next(t for t in u.repo(RunTaskRepository).list_for_run(run_id) if t.display_key == "P1.1/U1")
        assert task.current_attempt_id is not None
        attempt = u.repo(AttemptRepository).get(task.current_attempt_id)
        outputs = cast("list[dict[str, Any]]", (attempt.output_payload or {}).get("sealed_outputs", []))
        assert u.repo(PlanAcceptanceRepository).latest_for_run(run_id) is None
        observed = (task.status.value, len(outputs), bool(task.output_digest), attempt.state.value)
        assert observed == ("ready", 1, True, "running"), observed
        sealed_head = str(outputs[0]["manifest"]["mounts"][0]["head_commit"])
        u.commit()
    return sealed_head


def _assert_committed_head_fails(tmp_path: Path, sealed_head: str) -> None:
    git = _git_bin()
    repo, copy = tmp_path / "repo", tmp_path / "committed"
    for rel in ("src/importer.py", "tests/test_importer.py"):
        target = copy / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(subprocess.check_output([git, "show", f"HEAD:{rel}"], cwd=repo))
    test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_importer.py"],
        cwd=copy,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert test.returncode == 1, (test.stdout, test.stderr)
    assert b"1 failed" in test.stdout, (test.stdout, test.stderr)
    assert b"AssertionError" in test.stdout, (test.stdout, test.stderr)
    (repo / "src/importer.py").write_text((tmp_path / "corrected").read_text())
    head = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    diff = subprocess.check_output([git, "diff", "--name-only"], cwd=repo, text=True)
    assert head == sealed_head
    assert diff == "src/importer.py\n"


def _read_run_scope(h: Any, run_id: RunId) -> str:
    resp = _asgi_request(
        h.asgi,
        "GET",
        f"/api/v1/runs/{run_id}",
        headers={"Authorization": f"Bearer {h.owner_token}"},
    )
    assert resp.status == 200, resp.json()
    return str(resp.json()["acceptance_scope"])


def _read_run_state(h: Any, run_id: RunId) -> tuple[str, Any, Any]:
    with h.app.uow_factory(RequestMeta("verify", Surface.TEST, None, h.clock.now()), readonly=True) as u:
        run = u.repo(RunRepository).get(run_id)
        record = u.repo(PlanAcceptanceRepository).latest_for_run(run_id)
        return run.status.value, run.revision_id, record


def test_phase_selection_accepts_revision(tmp_path: Path) -> None:
    h = _build_harness()
    host, worker = register(h)
    run_id = start(h, example(), {"phases": ["P1"]})
    (tmp_path / "repo").mkdir()
    script = _write_scenario_stage_script(tmp_path, "control")
    env = _worker_env(tmp_path, worker)
    with _live_planner_server(h.app) as (base, _):
        cmd = _worker_cli_command(base, h, host, worker, script)
        for _n in range(3):
            r = subprocess.run(
                cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=False
            )
            assert _completed_one_assignment(r), (r.stdout, r.stderr)
    status, revision_id, record = _read_run_state(h, run_id)
    assert status == "completed"
    assert _read_run_scope(h, run_id) == "revision"
    assert record is not None
    assert record.accepted
    assert record.revision_id == revision_id


def test_worker_confirmed_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from planner.modules.execution.ports import CheckExecutionRepository
    from planner.modules.execution.public import AttemptRepository

    h = _build_harness()
    host, worker = register(h)
    run_id = start(h, example())
    (tmp_path / "repo").mkdir()
    script = _write_scenario_stage_script(tmp_path, "confirmed")
    env = _worker_env(tmp_path, worker)
    proc_ref: list[subprocess.Popen[str] | None] = [None]
    killed = _install_sigkill_after_agent_step(monkeypatch, proc_ref)
    with _live_planner_server(h.app) as (base, _):
        cmd = _worker_cli_command(base, h, host, worker, script)
        first = _run_worker_with_kill_hook(cmd, tmp_path, env, proc_ref)
        assert killed, (first.stdout, first.stderr)
        assert first.returncode == -signal.SIGKILL, (first.stdout, first.stderr)
        _recover_confirmed_agent_step(h, run_id, tmp_path)
        for _n in range(3):
            r = subprocess.run(
                cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=False
            )
            assert _completed_one_assignment(r), (r.stdout, r.stderr)

    status, revision_id, record = _read_run_state(h, run_id)
    assert status == "completed"
    assert _read_run_scope(h, run_id) == "revision"
    assert record is not None
    assert record.accepted
    assert record.revision_id == revision_id
    with h.app.uow_factory(RequestMeta("verify", Surface.TEST, None, h.clock.now()), readonly=True) as u:
        tasks = u.repo(RunTaskRepository).list_for_run(run_id)
        unit = next(t for t in tasks if t.display_key == "P1.1/U1")
        assert unit.current_attempt_id is not None
        attempts = u.repo(AttemptRepository)
        attempt = attempts.get(unit.current_attempt_id)
        (output,) = cast("list[dict[str, Any]]", (attempt.output_payload or {})["sealed_outputs"])
        (review,) = u.repo(ReviewRepository).list_for_run(run_id)
        assert review.tree_digest == unit.output_digest == output["manifest_digest"]
        assert output["tree_digest"] != review.tree_digest
        (check,) = u.repo(CheckExecutionRepository).list_for_task(unit.id)
        (checks_stage,) = (s for s in attempts.list_stages(attempt.id) if s.stage_type == "run_checks")
        assert check.id == uuid5(checks_stage.id, check.check_key)
    trace = (tmp_path / "trace").read_text().splitlines()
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


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(
            "resume_edit",
            marks=pytest.mark.xfail(
                reason="P0.1: resume_edit false acceptance until P0.1/2+P0.1/3",
            ),
        ),
        pytest.param(
            "omitted",
            marks=pytest.mark.xfail(
                reason="P0.1: omitted changed path false acceptance until P0.1/2+P0.1/3",
            ),
        ),
        pytest.param(
            "dirty",
            marks=pytest.mark.xfail(
                reason="P0.1: dirty worktree false acceptance until P0.1/2+P0.1/3",
            ),
        ),
        pytest.param(
            "drift",
            marks=pytest.mark.xfail(
                reason="P0.1: HEAD drift false acceptance until P0.1/2+P0.1/3",
            ),
        ),
    ],
)
def test_worker_false_acceptance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    h = _build_harness()
    host, worker = register(h)
    run_id = start(h, example())
    (tmp_path / "repo").mkdir()
    script = _write_scenario_stage_script(tmp_path, mode)
    env = _worker_env(tmp_path, worker)
    proc_ref: list[subprocess.Popen[str] | None] = [None]
    killed = _install_sigkill_after_agent_step(monkeypatch, proc_ref) if mode == "resume_edit" else []
    with _live_planner_server(h.app) as (base, _):
        cmd = _worker_cli_command(base, h, host, worker, script)
        if mode == "resume_edit":
            first = _run_worker_with_kill_hook(cmd, tmp_path, env, proc_ref)
            assert killed, (first.stdout, first.stderr)
            assert first.returncode == -signal.SIGKILL, (first.stdout, first.stderr)
            sealed_head = _recover_confirmed_agent_step(h, run_id, tmp_path)
            _assert_committed_head_fails(tmp_path, sealed_head)
        for _n in range(3):
            r = subprocess.run(
                cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=False
            )
            status, _, _ = _read_run_state(h, run_id)
            if not _completed_one_assignment(r) or status != "running":
                break

    if mode in {"omitted", "dirty", "drift"}:
        assert (tmp_path / "repo" / "extra.txt").is_file()
        git = _git_bin()
        if mode == "omitted":
            tracked = subprocess.check_output(
                [git, "ls-tree", "-r", "--name-only", "HEAD"], cwd=tmp_path / "repo", text=True
            )
            assert "extra.txt" in tracked.splitlines()
        elif mode == "drift":
            subprocess.run(
                [git, "rev-parse", "--verify", "HEAD^"],
                cwd=tmp_path / "repo",
                check=True,
                capture_output=True,
            )

    status, _, record = _read_run_state(h, run_id)
    scope = _read_run_scope(h, run_id)
    trace = (tmp_path / "trace").read_text().splitlines() if (tmp_path / "trace").exists() else []
    assert record is None or not record.accepted, (
        f"P0.1: {mode} falsely accepted revision (status={status}, scope={scope}, trace={trace})"
    )
