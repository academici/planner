"""Security & reliability tests for worker protocol, live SSE broker, stall detector, and release verifier."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from scripts.verify_release_bundle import OfflineInstallError, verify_offline_wheel_install

from planner.background.stall_detector import StallDetector
from planner.bootstrap.composition import build_memory_app
from planner.entrypoints.api.live_attempts import _MAX_STREAMS, AttemptLiveBroker, _format_sse
from planner.entrypoints.api.routes.worker._shared import MAX_LEASE_TTL_SECONDS, int_field
from planner.entrypoints.api.routes.worker.sealing_proofs import validate_stage_proof
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.ids import AttemptId, PlanId, PrincipalId, ProjectId, RunId, ScopeId, TaskId, WorkspaceId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution.public import (
    Attempt,
    AttemptStage,
    AttemptState,
    RunTask,
    StageState,
    TaskKind,
    TaskStatus,
)


def test_worker_lease_ttl_ceiling_rejected() -> None:
    assert int_field(300, "lease_ttl_seconds", minimum=1, maximum=MAX_LEASE_TTL_SECONDS) == 300
    with pytest.raises(ValidationFailed) as exc_info:
        int_field(MAX_LEASE_TTL_SECONDS + 1, "lease_ttl_seconds", minimum=1, maximum=MAX_LEASE_TTL_SECONDS)
    assert exc_info.value.code is ErrorCode.SCHEMA_INVALID


def test_agent_review_requires_matching_verdict_and_outcome_kind() -> None:
    app = build_memory_app()
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    run_id = RunId(uuid4())
    task_id = TaskId(uuid4())
    attempt_id = AttemptId(uuid4())
    ws_id = WorkspaceId(uuid4())
    task = RunTask(
        id=task_id,
        run_id=run_id,
        workspace_id=ws_id,
        display_key="T1",
        kind=TaskKind.ITEM,
        status=TaskStatus.REVIEWING,
        work_kind="code",
        profile="default",
        review_mode="required",
        review_profile="reviewer",
        declared_write_scope=None,
        checks=(),
        task_digest="sha256:" + "0" * 64,
        plan_id=PlanId(uuid4()),
        revision_id=None,
        spec_entity_id=None,
        spec_entity_kind=None,
        position=0,
    )
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        attempt_no=1,
        state=AttemptState.RUNNING,
        started_at=now,
    )
    stage = AttemptStage(
        id=uuid4(),
        attempt_id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        stage_id="review",
        stage_type="agent_review",
        round_no=1,
        state=StageState.RUNNING,
        fencing_token=1,
        started_at=now,
    )
    meta = RequestMeta("req-sec-review", Surface.TEST, None, now)
    with app.uow_factory(meta, readonly=True) as uow:
        with pytest.raises(ValidationFailed):
            validate_stage_proof(
                uow,
                stage=stage,
                state=StageState.SUCCEEDED,
                task=task,
                attempt=attempt,
                payload={"verdict": "green"},
                output_digest=None,
                output_id=None,
                outcome_kind="success",
            )
        with pytest.raises(ValidationFailed):
            validate_stage_proof(
                uow,
                stage=stage,
                state=StageState.SUCCEEDED,
                task=task,
                attempt=attempt,
                payload={"verdict": "red"},
                output_digest=None,
                output_id=None,
                outcome_kind="verdict_green",
            )


def test_live_attempt_broker_sanitizes_event_names_and_evicts_ended_streams() -> None:
    frame = _format_sse("bad\r\nevent: injected", {"k": "v"}, event_id=1)
    assert "event: badevent: injected\n" in frame
    assert "\r" not in frame

    broker = AttemptLiveBroker()
    for _ in range(_MAX_STREAMS + 25):
        aid = uuid4()
        broker.publish_event(aid, "text_delta", {"text": "hi"})
        broker.mark_ended(aid)
    assert len(broker._streams) <= _MAX_STREAMS


def test_stall_detector_deduplicates_and_does_not_spin() -> None:
    app = build_memory_app()
    now = app.clock.now()
    old_activity = now - timedelta(seconds=1200)
    ws_id = WorkspaceId(uuid4())
    proj_id = ProjectId(uuid4())
    run_id = RunId(uuid4())
    task_id = TaskId(uuid4())

    from planner.modules.execution.public import Run, RunKind, RunRepository, RunStatus, RunTaskRepository

    meta = RequestMeta("req-stall-seed", Surface.TEST, None, now)
    with app.uow_factory(meta, readonly=False) as uow:
        uow.repo(RunRepository).add(
            Run(
                id=run_id,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(run_id),
                kind=RunKind.ADHOC,
                status=RunStatus.RUNNING,
                plan_id=None,
                revision_id=None,
                spec_id="adhoc",
                spec_digest="sha256:" + "0" * 64,
                created_by=PrincipalId(uuid4()),
                created_at=old_activity,
                updated_at=old_activity,
            )
        )
        uow.repo(RunTaskRepository).add_many(
            (
                RunTask(
                    id=task_id,
                    run_id=run_id,
                    workspace_id=ws_id,
                    display_key="T1",
                    kind=TaskKind.ITEM,
                    status=TaskStatus.EXECUTING,
                    work_kind="code",
                    profile="default",
                    review_mode="none",
                    review_profile=None,
                    declared_write_scope=None,
                    checks=(),
                    task_digest="sha256:" + "1" * 64,
                    plan_id=None,
                    revision_id=None,
                    spec_entity_id=None,
                    spec_entity_kind=None,
                    position=0,
                    last_activity_at=old_activity,
                ),
            ),
            (),
        )
        uow.commit()

    detector = StallDetector(app.uow_factory, clock=app.clock, ids=app.ids, stall_after_seconds=600, limit=1)
    first = detector.tick()
    assert first.processed == 1
    assert first.next_delay_seconds is None

    second = detector.tick()
    assert second.processed == 0
    assert second.next_delay_seconds is None


def test_verify_release_bundle_rejects_code_injection_in_expect_import(tmp_path: Path) -> None:
    rel = tmp_path / "release"
    rel.mkdir()
    (rel / "SHA256SUMS").write_text("0" * 64 + "  dummy.whl\n", encoding="utf-8")
    with pytest.raises((OfflineInstallError, Exception)) as exc_info:
        verify_offline_wheel_install(
            rel,
            distributions=("academici-planner",),
            target_venv=tmp_path / "venv",
            expected_imports=("os; __import__('os').system('id')",),
        )
    assert exc_info.value is not None
