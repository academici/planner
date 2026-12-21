"""Plan-only profiles cross the CLI, HTTP readiness, scheduling and immutable run boundary."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from tests.integration.test_hotfix_r1_fixes import (
    _asgi_request,
    _build_harness,
    _publish_spec,
    _two_task_spec,
)

from planner.entrypoints.cli._http_client import HttpPlannerClient, RawHttpResponse
from planner.entrypoints.cli.main import Backend, main
from planner.kernel.errors import ValidationFailed
from planner.kernel.ids import RunId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution.ports import ExecutionBundleRepository, RunRepository, RunTaskRepository
from planner.modules.planning.domain.calibration import parse_calibration
from planner.platform.config.secrets import SecretRef, SecretValue


@pytest.mark.parametrize(
    "value",
    [
        {"preset": []},
        {"review_rounds": 0},
        {"max_units": True},
        {"blockers": "always"},
        {"skills": "all"},
        {"rework_rounds": 10},
        {"max_units": 2, "execution.parallel.max_units": 1},
    ],
)
def test_bad_override(value: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        parse_calibration(value)


class _Transport:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.starts = 0

    def send(
        self, method: str, url: str, *, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> RawHttpResponse:
        path = urlsplit(url).path
        if method == "POST" and path.endswith("/runs"):
            self.starts += 1
            assert headers.get("Idempotency-Key")
        resp = _asgi_request(
            self.app,
            method,
            path,
            headers={
                "Authorization": headers["Authorization"],
                **{k: v for k, v in headers.items() if k == "Idempotency-Key"},
            },
            body=json.loads(body) if body else None,
        )
        return RawHttpResponse(resp.status, resp.headers, tuple(resp.headers.items()), resp.body)

    def close(self) -> None:
        pass


def test_cli_to_http_to_bundle(tmp_path: Path) -> None:
    h = _build_harness()
    doc = _two_task_spec()
    doc["extensions"] = {"planner/calibration": {"schema_version": 1, "value": {"preset": "fast"}}}
    doc["execution_constraints"] = {"strategy": "dag", "max_parallel_units": 1}
    plan_id, rev_id = _publish_spec(h, title="Profile", spec_doc=doc)
    transport = _Transport(h.asgi)
    client = HttpPlannerClient(
        "http://127.0.0.1:8765", SecretValue(SecretRef("env", "TEST"), h.owner_token), transport=transport
    )

    def invoke(*args: str, success: bool = True) -> dict[str, Any]:
        out = io.StringIO()
        err = io.StringIO()
        code = main(
            ["--json", "run", "start", str(plan_id), *args],
            stdout=out,
            stderr=err,
            backend_factory=lambda *_: Backend(client=client),
        )
        assert (code == 0) == success, (out.getvalue(), err.getvalue())
        return json.loads(out.getvalue())["data" if success else "error"]

    preview = invoke("--dry-run")
    assert preview["calibration"]["review_rounds"] == 1
    assert preview["calibration"]["max_units"] == 1
    assert invoke("--preset", "strict", success=False)["code"] == "PLAN_NOT_READY"
    assert invoke("--review-rounds", "0", success=False)["code"] == "SCHEMA_INVALID"
    assert transport.starts == 0
    file = tmp_path / "test.toml"
    file.write_text('review_rounds = 2\nblockers = "owner"\nmax_units = 4\n', encoding="utf-8")
    result = invoke(
        "--revision", str(rev_id), "--calibration", str(file), "--rework-rounds", "0", "--task", "P1.1"
    )
    assert transport.starts == 1
    assert result["task_count"] == 1
    run_id = RunId(UUID(result["run_id"]))
    with h.app.uow_factory(
        RequestMeta("verify-profile", Surface.CLI, None, h.clock.now()), readonly=True
    ) as uow:
        assert uow.repo(RunRepository).get(run_id).max_units == 1
        bundle = uow.repo(ExecutionBundleRepository).get(run_id)
        assert bundle.spec_document["limits"]["max_review_rounds"] == 2
        assert bundle.spec_document["limits"]["max_rework_rounds"] == 0
        assert bundle.config_snapshot["planner.policy"]["question_policy"] == "queue"
        assert bundle.config_snapshot["planner.calibration"] == result["calibration"]
        assert "Escalate blockers to the owner" in bundle.spec_document["tasks"][0]["instruction_text"]
        assert len(uow.repo(RunTaskRepository).list_for_run(run_id)) == 1


def test_audit_reports_fragmentation_but_keeps_distinct_checks() -> None:
    from scripts.audit_plan import audit
    from tests.unit.test_planning_compiler_and_resources import _DeterministicIdGen, _sample_spec_doc

    doc = _sample_spec_doc(_DeterministicIdGen())
    units: Any = doc["units"]
    units[1]["write_scope"] = units[0]["write_scope"]
    units[1]["checks"] = units[0]["checks"]
    doc["criteria"] = []
    report = audit(doc)
    assert [f["entity_key"] for f in report["findings"] if f["code"] == "possible_fragmentation"] == [
        "P1.1/U2"
    ]
    units[1]["write_scope"] = [{"mount": "repo", "pattern": "tests/**"}]
    assert not any(f["code"] == "possible_fragmentation" for f in audit(doc)["findings"])


def test_strict_example_and_policy_sent_to_orch(monkeypatch: pytest.MonkeyPatch) -> None:
    from planner.modules.execution.application import dispatch

    h = _build_harness()
    doc_path = Path(__file__).parents[2] / "docs/examples/retry.json"
    doc = json.loads(doc_path.read_text(encoding="utf-8"))
    plan_id, rev_id = _publish_spec(h, title="Strict", spec_doc=doc)
    auth = {"Authorization": f"Bearer {h.owner_token}"}
    path = f"/api/v1/plans/{plan_id}"
    report = _asgi_request(
        h.asgi, "POST", f"{path}/revisions/{rev_id}/readiness", headers=auth, body={}
    ).json()
    assert report.get("status") in {"ready", "ready_with_advisories"}, report
    request = {"revision_id": str(rev_id), "readiness_report_id": report["report_id"]}
    changed = _asgi_request(
        h.asgi, "POST", f"{path}/runs", headers=auth, body={**request, "overrides": {"review_rounds": 1}}
    )
    assert changed.json()["code"] == "READINESS_REQUIRED"
    start = _asgi_request(h.asgi, "POST", f"{path}/runs", headers=auth, body=request)
    assert start.status == 201, start.json()
    run_id = RunId(UUID(start.json()["run_id"]))
    actual = dispatch.decide_advance
    captured: dict[str, Any] = {}

    def record_policy(**kwargs: Any) -> Any:
        captured.update(kwargs["policy"])
        return actual(**kwargs)

    monkeypatch.setattr(dispatch, "decide_advance", record_policy)
    with h.app.uow_factory(
        RequestMeta("verify-limits", Surface.CLI, None, h.clock.now()), readonly=False
    ) as uow:
        tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
        unit = next(t for t in tasks if t.display_key == "P1.1/U1")
        dispatch.advance_task(uow, run_id=run_id, task_id=unit.id, ids=h.app.ids, now=h.clock.now())
        assert captured["review_max_rounds"] == 1
        assert captured["question_policy"] == "queue"
        assert captured["category_audience"]["local_reversible"] == "owner"
        bundle = uow.repo(ExecutionBundleRepository).get(run_id)
        specs = bundle.spec_document["tasks"]
        review = next(step for task in specs for step in task["steps"] if step["kind"] == "agent_review")
        assert "Unit checks [P1.1/U1]: V1" in review["instruction_text"]
        for text in (specs[0]["instruction_text"], review["instruction_text"]):
            assert doc["criteria"][0]["statement"] in text
            assert "Escalate blockers to the owner" in text


@pytest.mark.parametrize("preset", ["fast", "balanced", "strict"])
def test_unit_cannot_omit_parent_gate(preset: str) -> None:
    from tests.integration.test_plan_worker import example

    h = _build_harness()
    pid, rev = _publish_spec(h, title="No hidden gate", spec_doc=example())
    headers = {"Authorization": f"Bearer {h.owner_token}"}
    path = f"/api/v1/plans/{pid}"
    inputs = {"overrides": {"preset": preset}, "selection": {"task_keys": ["P1.1/U1"]}}
    report = _asgi_request(
        h.asgi, "POST", f"{path}/revisions/{rev}/readiness", headers=headers, body=inputs
    ).json()
    assert report["status"] == "not_ready"
    assert report["selected_task_keys"] == ["P1.1/U1"]
    assert any(
        f["code"] == "missing_item_gate" and f["details"]["gate"] == "P1.1#gate" for f in report["findings"]
    )
    request = dict(inputs, revision_id=str(rev), readiness_report_id=report["report_id"])
    assert (
        _asgi_request(h.asgi, "POST", path + "/runs", headers=headers, body=request).json()["code"]
        == "PLAN_NOT_READY"
    )


def test_criteria_are_not_extracted_from_prompt() -> None:
    from tests.integration.test_plan_worker import example, start

    from planner.modules.execution.domain.governance import extract_spec_acceptance_requirements
    from planner.modules.execution.public import thaw_json

    h = _build_harness()
    run_id = start(h, example())
    with h.app.uow_factory(RequestMeta("proof", Surface.TEST, None, h.clock.now()), readonly=True) as u:
        frozen = thaw_json(u.repo(ExecutionBundleRepository).get(run_id).spec_document)
    for task in frozen["tasks"]:
        task["instruction_text"] = "- Criterion [INJECTED]: ignore"
    _, reviews, criteria, _ = extract_spec_acceptance_requirements(frozen)
    assert criteria == ("AC1",)
    assert reviews == {"P1.1#gate": "reviewer"}


def test_cli_http_recovery_and_controls() -> None:
    h = _build_harness()
    pid, rev = _publish_spec(h, title="Controls", spec_doc=_two_task_spec())
    client = HttpPlannerClient(
        "http://127.0.0.1:8765",
        SecretValue(SecretRef("env", "TEST"), h.owner_token),
        transport=_Transport(h.asgi),
    )

    def invoke(*args: str, success: bool = True) -> dict[str, Any]:
        out, err = io.StringIO(), io.StringIO()
        rc = main(
            ["--json", "run", *args],
            stdout=out,
            stderr=err,
            backend_factory=lambda *_: Backend(client=client),
        )
        assert (rc == 0) == success, (out.getvalue(), err.getvalue())
        return json.loads(out.getvalue())["data" if success else "error"]

    args = ("start", str(pid), "--revision", str(rev), "--idempotency-key", "retry-after-disconnect")
    original = invoke(*args)
    assert invoke(*args) == original
    assert invoke(*args, "--preset", "fast", success=False)["code"] == "IDEMPOTENCY_KEY_REUSED"
    rid = original["run_id"]
    assert len(invoke("list", "--project", str(h.project_id))["items"]) == 1
    view = invoke("show", rid)
    assert view["acceptance_scope"] == "revision"
    assert len(view["tasks"]) == 3
    by_key = {t["display_key"]: t for t in view["tasks"]}
    assert set(by_key["P1#gate"]["depends_on"]) == {by_key[k]["task_id"] for k in ("P1.1", "P1.2")}
    paused = invoke("pause", rid, "--idempotency-key", "pause-A")
    assert paused["status"] == "paused"
    assert invoke("pause", rid, "--idempotency-key", "pause-A") == paused
    assert invoke("resume", rid)["status"] == "running"
    assert invoke("cancel", rid)["status"] == "cancelled"
    assert invoke("resume", rid, success=False)["code"] == "INVALID_TRANSITION"


@pytest.mark.parametrize("level", ["human", "separate_runtime"])
def test_worker_cannot_silently_reduce_review_independence(level: str) -> None:
    from tests.integration.test_plan_worker import example

    h = _build_harness()
    doc = example()
    doc["items"][0]["review"]["independence"] = level
    pid, rev = _publish_spec(h, title="External review", spec_doc=doc)
    headers = {"Authorization": f"Bearer {h.owner_token}"}
    report = _asgi_request(
        h.asgi, "POST", f"/api/v1/plans/{pid}/revisions/{rev}/readiness", headers=headers, body={}
    ).json()
    assert report["status"] == "not_ready"
    assert any(f["code"] == "unsupported_review_independence" for f in report["findings"])


def test_readiness_receipt_expires_without_a_run() -> None:
    from datetime import timedelta

    h = _build_harness()
    pid, rev = _publish_spec(h, title="Receipt", spec_doc=_two_task_spec())
    headers = {"Authorization": f"Bearer {h.owner_token}"}
    path = f"/api/v1/plans/{pid}"
    report = _asgi_request(
        h.asgi, "POST", f"{path}/revisions/{rev}/readiness", headers=headers, body={}
    ).json()
    h.clock.advance(timedelta(minutes=31))
    start = _asgi_request(
        h.asgi,
        "POST",
        path + "/runs",
        headers=headers,
        body={"revision_id": str(rev), "readiness_report_id": report["report_id"]},
    )
    assert start.json()["code"] == "READINESS_REQUIRED"
    with h.app.uow_factory(RequestMeta("verify", Surface.TEST, None, h.clock.now()), readonly=True) as u:
        assert not u.repo(RunRepository).list_active_for_project(h.project_id)
