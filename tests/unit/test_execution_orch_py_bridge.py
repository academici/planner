"""Unit & PyO3 bridge tests for planner execution, context, runtimes, project_hooks, and background services.

Verifies against live ``orch_native`` (PyO3 ``cp312-abi3``):
- Unified ``ExecutionSpec`` v1 across planned runs, clean ad-hoc runs (no ``quick-fix``),
  and standalone reviews (no dummy revision and no ``P1.1``).
- ``orch_native.select_ready_tasks``, ``orch_native.decide_advance``, ``orch_native.route_role``,
  ``orch_native.estimate_tokens``, and ``orch_native.verify_finalization`` delegation.
- Negative invariants:
  * Stale ``fencing_token`` and late ``RecordStageResult`` rejection.
  * Mismatched ``estimator_id`` / digest / selection rejection via ``orch_native.verify_finalization``.
  * Impossibility of bypassing mandatory plan stages via ``run_adhoc`` or ``plan_guard``.
- Governance: ``PlanAcceptance``, carry-forward, budgets, inbox, tree-immutability on reviews.
- Project hooks: ``plan_guard``, ``review_gate``, ``session_context``, ``run_report``.
- Background services: ``Autopilot``, ``LeaseSweeper``, ``StallDetector``, ``TimeoutEnforcer``,
  ``JanitorService``, ``OutboxRelayService``, and ``ServiceRunner``.
- Strict SQL foreign keys in ``0001_planner_baseline.sql``, offline Postgres adapter row mapping,
  and fail-closed behavior when ``orch_native`` is absent.
"""

from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, cast, override
from uuid import UUID

import pytest

from planner.adapters.memory import (
    CONTEXT_REPOSITORIES,
    EXECUTION_REPOSITORIES,
    POLICY_REPOSITORIES,
    RUNTIMES_REPOSITORIES,
)
from planner.adapters.memory.core import REPOSITORIES as CORE_REPOSITORIES
from planner.adapters.memory.uow import InMemoryBackend, InMemoryUowFactory, MemoryRepoFactories
from planner.background import (
    Autopilot,
    JanitorService,
    LeaseSweeper,
    OutboxRelayService,
    ServiceRunner,
    StallDetector,
    TimeoutEnforcer,
    build_janitor_tasks,
)
from planner.kernel.clock import Clock
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    CapabilityUnavailable,
    Conflict,
    Forbidden,
    PreconditionFailed,
    ValidationFailed,
)
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import (
    ContextManifestId,
    EntityId,
    FileVersionId,
    HostId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    WorkerId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.context.domain import orch_bridge as context_bridge
from planner.modules.context.public import (
    ESTIMATOR_ID,
    BlockType,
    BudgetClass,
    ContextManifestRepository,
    DraftBlockInput,
    HostInputRequest,
    ManifestState,
    PhaseBSubmission,
    StoredContextManifest,
    assemble_context_draft,
    explain_context,
    finalize_context_manifest,
    get_context_manifest,
)
from planner.modules.execution.domain import orch_bridge as execution_bridge
from planner.modules.execution.public import (
    AdhocRequestInput,
    AssignmentState,
    BudgetAccount,
    BudgetRepository,
    DecisionRequestStatus,
    ReviewRequestInput,
    ReviewTarget,
    ReviewVerdict,
    RunKind,
    RunRepository,
    RunStatus,
    RunTaskRepository,
    StageState,
    TaskStatus,
    advance_task,
    answer_decision_request,
    begin_stage,
    carry_forward_task_result,
    claim_assignment,
    consume_budget,
    finalize_stage_context,
    heartbeat_assignment,
    open_decision_request,
    pause_run,
    record_review_verdict,
    record_stage_result,
    request_review,
    reserve_budget,
    resume_run,
    run_adhoc,
    run_plan_acceptance,
    schedule_ready_tasks,
    start_planned_run,
    verify_review_tree_freshness,
)
from planner.modules.planning.domain.canonical import (
    CANONICALIZATION_VERSION,
    normalize_document,
    specification_digest,
)
from planner.modules.planning.domain.compile_graph import COMPILER_VERSION
from planner.modules.planning.domain.revision import SCHEMA_VERSION, RevisionMeta, RevisionOrigin
from planner.modules.planning.domain.specification import SPECIFICATION_URN, Specification, from_document
from planner.modules.planning.public import compile_revision_to_execution_spec
from planner.modules.project_hooks.public import (
    MAX_SESSION_CONTEXT_BYTES,
    HookMode,
    HookVerdict,
    check_plan_guard,
    check_review_gate,
    evaluate_host_hook,
    generate_run_report,
    render_session_context,
)
from planner.modules.runtimes.domain import orch_bridge as runtimes_bridge
from planner.modules.runtimes.public import (
    Capability,
    CapabilityStatus,
    Effort,
    HostModelAvailability,
    HostRuntimeRecord,
    ModelCatalog,
    ModelCatalogRepository,
    ModelClass,
    ModelEntry,
    ModelStatus,
    ProjectRuntimePolicy,
    RouteAdmission,
    RouteRequest,
    RuntimeCatalogSection,
    explain_routing,
    record_capability_verification,
    record_host_runtimes,
    set_project_runtime_policy,
)
from planner.platform.logging.logger import StructLogger
from planner.platform.schema.registry import SchemaRegistry

# ---------------------------------------------------------------------------
# Deterministic test fixtures (clock, ids, in-memory UoW backend)
# ---------------------------------------------------------------------------


class FakeClock(Clock):
    def __init__(self, start: datetime) -> None:
        self._now = start

    @override
    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now


class SeqIds(IdGenerator):
    def __init__(self, seed: int = 1) -> None:
        self._n = seed

    @override
    def new_id(self) -> UUID:
        val = UUID(int=(0x01900000_0000_7000_8000_000000000000 + self._n))
        self._n += 1
        return val


class _PermissiveSchemas(SchemaRegistry):
    def __init__(self) -> None:
        super().__init__({})

    @override
    def get(self, urn: str) -> Mapping[str, JsonValue]:
        del urn
        return {"type": "object"}

    @override
    def require_valid(self, urn: str, instance: Any) -> None:
        del urn, instance


class _TestBackend:
    def __init__(self, clock: FakeClock, ids: SeqIds) -> None:
        factories: MemoryRepoFactories = {
            **CORE_REPOSITORIES,
            **POLICY_REPOSITORIES,
            **RUNTIMES_REPOSITORIES,
            **CONTEXT_REPOSITORIES,
            **EXECUTION_REPOSITORIES,
        }
        self._inner = InMemoryBackend(
            factories=factories,
            schemas=_PermissiveSchemas(),
            subscriptions={},
            ids=ids,
            clock=clock,
        )
        self.uow: InMemoryUowFactory = self._inner.uow_factory()


def _make_backend(clock: FakeClock, ids: SeqIds) -> _TestBackend:
    return _TestBackend(clock, ids)


def _meta(clock: FakeClock, n: int = 1) -> RequestMeta:
    return RequestMeta(
        request_id=f"req_{n:026d}",
        surface=Surface.TEST,
        idempotency_key=None,
        received_at=clock.now(),
    )


def _sample_specification(
    *,
    plan_id: PlanId,
    revision_id: RevisionId,
    ids: SeqIds,
    now: datetime,
    u2_scope: str = "src/b/**",
    u1_id_override: EntityId | None = None,
    u2_id_override: EntityId | None = None,
    item_id_override: EntityId | None = None,
    revision_no: int = 1,
) -> tuple[Specification, RevisionMeta, dict[str, tuple[EntityId, str]]]:
    phase_id = EntityId(ids.new_id())
    item_id = item_id_override or EntityId(ids.new_id())
    u1_id = u1_id_override or EntityId(ids.new_id())
    u2_id = u2_id_override or EntityId(ids.new_id())
    crit_id = EntityId(ids.new_id())
    chk_id = EntityId(ids.new_id())

    raw_doc: dict[str, Any] = {
        "schema": SPECIFICATION_URN,
        "title": "Execution Bridge Plan",
        "goal": "Ship core execution bridge",
        "phases": [
            {
                "id": str(phase_id),
                "key": "P1",
                "title": "Phase 1",
                "goal": "Implement bridge",
                "design_state": "detailed",
            }
        ],
        "items": [
            {
                "id": str(item_id),
                "key": "P1.1",
                "phase": "P1",
                "title": "Bridge item",
                "summary": "Implement orch bridge",
                "why": "Zero duplication",
                "work_kind": "code",
                "deliverables": ["Execution bridge"],
                "review": {
                    "mode": "required",
                    "profile": "reviewer",
                    "independence": "separate_session",
                    "max_rounds": 2,
                    "covers": ["P1.1"],
                    "required_evidence": ["diff", "checks"],
                },
            }
        ],
        "checks": [
            {
                "id": str(chk_id),
                "key": "V1",
                "owner": "P1.1",
                "title": "Lint",
                "kind": "command",
                "category": "acceptance",
                "required": True,
                "definition": {"argv": ["ruff", "check"], "cwd": {"mount": "repo", "path": "."}},
            }
        ],
        "units": [
            {
                "id": str(u1_id),
                "key": "P1.1/U1",
                "title": "Core adapter",
                "goal": "Implement core",
                "unit_kind": "implementation",
                "work_kind": "code",
                "mode": "delegate",
                "write_scope": [{"mount": "repo", "pattern": "src/a/**"}],
                "checks": ["V1"],
                "instructions_md": "Implement core adapter cleanly.",
            },
            {
                "id": str(u2_id),
                "key": "P1.1/U2",
                "title": "Follow-up adapter",
                "goal": "Implement follow-up",
                "unit_kind": "implementation",
                "work_kind": "code",
                "mode": "delegate",
                "depends_on": ["P1.1/U1"],
                "write_scope": [{"mount": "repo", "pattern": u2_scope}],
                "checks": ["V1"],
                "instructions_md": "Implement follow-up adapter cleanly.",
            },
        ],
        "criteria": [
            {
                "id": str(crit_id),
                "key": "AC1",
                "owner": "P1.1",
                "statement": "Lint passes",
                "verification_mode": "check",
            }
        ],
    }
    normalized = normalize_document(raw_doc)
    spec, _ = from_document(normalized)
    meta = RevisionMeta(
        id=revision_id,
        plan_id=plan_id,
        workspace_id=WorkspaceId(ids.new_id()),
        revision_no=revision_no,
        parent_revision_id=None,
        schema_version=SCHEMA_VERSION,
        content_digest=specification_digest(normalized),
        canonicalization_version=CANONICALIZATION_VERSION,
        compiler_version=COMPILER_VERSION,
        origin=RevisionOrigin.DRAFT,
        restored_from_revision_id=None,
        published_by=PrincipalId(ids.new_id()),
        published_at=now,
        change_reason="initial revision",
    )
    bindings = {
        "P1.1/U1": (u1_id, "unit"),
        "P1.1/U2": (u2_id, "unit"),
        "P1.1": (item_id, "item"),
    }
    return spec, meta, bindings


def _golden_verify_finalization_fixture() -> dict[str, Any]:
    """Golden positive verify_finalization payload verified against Rust ``orch-context``."""
    draft_digest = "sha256:9984b2840c05043eb4ed5e3715716f69ba53e073342a67c4deb1616fb6b392d0"
    prompt_digest = "sha256:6077262a298c966fccc0ac5195016693e5c6cd9edad2e4a4d0cbf0b5520fb155"
    expected_finalization_digest = "sha256:7ddc57398974cc3ad8995001c50614e0c0b06635483d7a5b55fea08066423c3e"
    stored_draft: dict[str, Any] = {
        "id": "01900000-0000-7000-8000-000000000701",
        "state": "draft",
        "draft_digest": draft_digest,
        "mode": None,
        "task_digest": None,
        "prompt_digest": None,
        "prompt_file_version_id": None,
        "total_tokens_estimate": None,
        "total_limit": 50000,
        "budgets": {
            "core": {"tokens": None, "limit": None},
            "task": {"tokens": None, "limit": None},
            "supporting": {"tokens": None, "limit": None},
            "retrieval": {"tokens": None, "limit": None},
        },
        "blocks": [
            {
                "ordinal": 0,
                "block_ref": "d:0",
                "position": None,
                "block_type": "system_constraints",
                "budget_class": "core",
                "mandatory": True,
                "source_kind": "spec",
                "source_ref": "src:system_constraints:0",
                "source_version": "v1",
                "trust": "system",
                "tokens_estimate": 14,
                "content_digest": "sha256:8b734f20e1ce35644e6433ab418566ba15cb393983a634b78897e04f89170487",
                "included": None,
                "reason": "mandatory",
                "detail": None,
                "atomic_group": None,
                "content_stored": True,
                "research_query_ids": [],
            },
            {
                "ordinal": 1,
                "block_ref": "d:1",
                "position": None,
                "block_type": "role_contract",
                "budget_class": "core",
                "mandatory": True,
                "source_kind": "spec",
                "source_ref": "src:role_contract:1",
                "source_version": "v1",
                "trust": "system",
                "tokens_estimate": 10,
                "content_digest": "sha256:d261163eb6cc5da5c132a369e22b45a2c92be75f63698530d5e046c35dc9737e",
                "included": None,
                "reason": "mandatory",
                "detail": None,
                "atomic_group": None,
                "content_stored": True,
                "research_query_ids": [],
            },
            {
                "ordinal": 2,
                "block_ref": "d:2",
                "position": None,
                "block_type": "run_rules",
                "budget_class": "core",
                "mandatory": True,
                "source_kind": "spec",
                "source_ref": "src:run_rules:2",
                "source_version": "v1",
                "trust": "system",
                "tokens_estimate": 14,
                "content_digest": "sha256:30c104bf6cfb4cbd88d427b3564b3a6b20cdfc3e43246d3def1e9bedcd377e6d",
                "included": None,
                "reason": "mandatory",
                "detail": None,
                "atomic_group": None,
                "content_stored": True,
                "research_query_ids": [],
            },
            {
                "ordinal": 3,
                "block_ref": "d:3",
                "position": None,
                "block_type": "task_contract",
                "budget_class": "task",
                "mandatory": True,
                "source_kind": "spec",
                "source_ref": "src:task_contract:3",
                "source_version": "v1",
                "trust": "system",
                "tokens_estimate": 175,
                "content_digest": "sha256:bec36ffe33535d7343eb58582abfe42f1742f658209c3e96593d09391ab0b4fb",
                "included": None,
                "reason": "mandatory",
                "detail": None,
                "atomic_group": None,
                "content_stored": True,
                "research_query_ids": [],
            },
            {
                "ordinal": 4,
                "block_ref": "d:4",
                "position": None,
                "block_type": "acceptance",
                "budget_class": "task",
                "mandatory": True,
                "source_kind": "spec",
                "source_ref": "src:acceptance:4",
                "source_version": "v1",
                "trust": "system",
                "tokens_estimate": 14,
                "content_digest": "sha256:76fd28de00f40bccc238cf56b67a356cad1f8f0a708504a750f69c22bb6543bd",
                "included": None,
                "reason": "mandatory",
                "detail": None,
                "atomic_group": None,
                "content_stored": True,
                "research_query_ids": [],
            },
            {
                "ordinal": 5,
                "block_ref": "d:5",
                "position": None,
                "block_type": "result_contract",
                "budget_class": "core",
                "mandatory": True,
                "source_kind": "spec",
                "source_ref": "src:result_contract:5",
                "source_version": "v1",
                "trust": "system",
                "tokens_estimate": 14,
                "content_digest": "sha256:d46cad67f51d5be1b287ca437fab829e8df48f5742cedf6d9ccfea4f8cedfa09",
                "included": None,
                "reason": "mandatory",
                "detail": None,
                "atomic_group": None,
                "content_stored": True,
                "research_query_ids": [],
            },
        ],
        "host_facts": None,
        "skills_trace": {"skills_budget": 500, "skills_remaining": 500},
        "diagnostics": [],
        "estimator_id": "heuristic-v1",
        "assembler_version": 1,
        "finalized_at": None,
        "host_inputs": [
            {
                "request_id": "hi:0",
                "kind": "repository_path",
                "mount": "repo",
                "path": "src/app.py",
                "alternatives": [],
                "selector": {
                    "kind": "whole",
                    "sections": [],
                    "heading": None,
                    "line_from": None,
                    "line_to": None,
                },
                "max_bytes": 4096,
                "required": False,
                "block_type": "materials",
                "trust": "repository",
                "source_ref": "repo:repo/src/app.py",
                "follow_symlinks": True,
                "skip_if_resolved_in": [],
            }
        ],
        "runtime_self_loaded": [],
    }
    return {
        "stored_draft": stored_draft,
        "draft_digest": draft_digest,
        "estimator_id": "heuristic-v1",
        "host_meta": [
            {
                "request_id": "hi:0",
                "status": "ok",
                "resolved_path": "src/app.py",
                "text_digest": "sha256:bb21656d1cfa6382d10715eb76b0e1b9e73269dc29da79441b4e04a6c22216c0",
                "size_bytes": 7,
                "tokens_estimate": 14,
                "research_query_ids": [],
            }
        ],
        "facts_meta": {
            "deps": ["pytest"],
            "work_paths_count": 1,
            "work_paths_truncated": False,
            "work_paths": [["repo", "src/app.py"]],
        },
        "claimed_selection": {
            "mode": "full",
            "task_digest": "sha256:2720ceaadb0f9752eb0e7934fbc46900ad53b6eeef0e39e5278110087ad6a79e",
            "total_tokens": 255,
            "included": [
                ["d:0", 0],
                ["d:1", 1],
                ["d:2", 2],
                ["d:3", 3],
                ["d:4", 4],
                ["h:hi:0", 5],
                ["d:5", 6],
            ],
            "excluded": [],
            "class_usage": {"core": 52, "task": 189, "supporting": 14, "retrieval": 0},
        },
        "rendered_prompt_digest": prompt_digest,
        "artifact_prompt_digest": prompt_digest,
        "prompt_file_version_id": "01900000-0000-7000-8000-000000000702",
        "finalized_at": "2026-11-15T07:00:00+00:00",
        "store_host_content": False,
        "runtime_self_loaded": [],
        "expected_finalization_digest": expected_finalization_digest,
    }


# ---------------------------------------------------------------------------
# 1. Planned run: ExecutionSpec -> orch-py select_ready_tasks / decide_advance -> PlanAcceptance
# ---------------------------------------------------------------------------


def test_planned_run_unified_execution_spec_orch_py_and_plan_acceptance() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 12, 0, tzinfo=UTC))
    ids = SeqIds()
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    scope_id = ScopeId(plan_id)
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree_digest = "sha256:" + "a" * 64

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    exec_spec = compile_revision_to_execution_spec(spec, meta)
    assert exec_spec.mode == "plan_compiled"

    with backend.uow(_meta(clock, 1)) as uow:
        run, bundle, tasks = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=scope_id,
            plan_id=plan_id,
            revision_id=rev_id,
            spec=exec_spec,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        assert run.kind is RunKind.PLAN
        assert run.plan_id == plan_id
        assert run.revision_id == rev_id
        assert bundle.spec_digest == exec_spec.spec_digest

        # orch_native.select_ready_tasks chooses only unblocked P1.1/U1 (not dependent P1.1/U2)
        ready = schedule_ready_tasks(uow, run_id=run.id)
        by_key = {t.display_key: t for t in tasks}
        assert ready == (by_key["P1.1/U1"].id,)

        # Claim + orch_native.decide_advance with version check
        assign, _lease, _att, assigned_task = claim_assignment(
            uow,
            run_id=run.id,
            task_id=by_key["P1.1/U1"].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        assert assign.fencing_token == 1

        # Version conflict rejected directly by orch_native.decide_advance
        with pytest.raises(Conflict) as conflict_exc:
            advance_task(
                uow,
                run_id=run.id,
                task_id=assigned_task.id,
                ids=ids,
                now=clock.now(),
                expected_state_version=999,
            )
        assert conflict_exc.value.code is ErrorCode.VERSION_CONFLICT

        decision, record, _ = advance_task(
            uow,
            run_id=run.id,
            task_id=assigned_task.id,
            ids=ids,
            now=clock.now(),
            expected_state_version=assigned_task.row_version,
        )
        assert decision.action == "run_stage"
        assert decision.stage_id == "prepare"
        assert record.advance_rule == decision.advance_rule

        # Stage execution
        begin_stage(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
        )
        record_stage_result(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            state=StageState.SUCCEEDED,
            now=clock.now(),
            output_digest="sha256:" + "b" * 64,
            complete_assignment=True,
        )

        # Accepting P1.1/U1 automatically unblocks P1.1/U2 via orch_native.select_ready_tasks
        task_repo = uow.repo(RunTaskRepository)
        u1_cur = task_repo.get(by_key["P1.1/U1"].id)
        task_repo.save(
            replace(u1_cur, status=TaskStatus.ACCEPTED, row_version=u1_cur.row_version + 1),
            expected_version=u1_cur.row_version,
        )
        assert schedule_ready_tasks(uow, run_id=run.id) == (by_key["P1.1/U2"].id,)

        # PlanAcceptance rejects while tasks are still not accepted
        with pytest.raises(PreconditionFailed) as not_acc:
            run_plan_acceptance(
                uow,
                run_id=run.id,
                decided_by=actor_id,
                ids=ids,
                now=clock.now(),
                required_criteria=("AC1",),
                satisfied_criteria=(),
                current_tree_digest=tree_digest,
            )
        assert not_acc.value.code is ErrorCode.NOT_ACCEPTABLE

        # Accept all tasks and attach green reviews for review_required tasks
        task_repo = uow.repo(RunTaskRepository)
        for task in task_repo.list_for_run(run.id):
            task_repo.save(
                replace(task, status=TaskStatus.ACCEPTED, row_version=task.row_version + 1),
                expected_version=task.row_version,
            )
            if task.review_mode == "required":
                record_review_verdict(
                    uow,
                    run_id=run.id,
                    task_id=task.id,
                    profile="reviewer",
                    verdict=ReviewVerdict.GREEN,
                    tree_digest=tree_digest,
                    open_blockers=0,
                    summary="LGTM",
                    ids=ids,
                    now=clock.now(),
                )

        # PlanAcceptance fails if tree digest changed after review
        with pytest.raises(PreconditionFailed) as stale_acc:
            run_plan_acceptance(
                uow,
                run_id=run.id,
                decided_by=actor_id,
                ids=ids,
                now=clock.now(),
                required_criteria=("AC1",),
                satisfied_criteria=("AC1",),
                current_tree_digest="sha256:" + "f" * 64,
            )
        assert stale_acc.value.code is ErrorCode.NOT_ACCEPTABLE

        # PlanAcceptance succeeds with fresh green review + satisfied criteria
        evaluation, acc_record = run_plan_acceptance(
            uow,
            run_id=run.id,
            decided_by=actor_id,
            ids=ids,
            now=clock.now(),
            required_criteria=("AC1",),
            satisfied_criteria=("AC1",),
            current_tree_digest=tree_digest,
        )
        assert evaluation.accepted is True
        assert acc_record.accepted is True
        assert uow.repo(RunRepository).get(run.id).status is RunStatus.COMPLETED
        uow.commit()


# ---------------------------------------------------------------------------
# 2. Clean ad-hoc run (no quick-fix) & impossible bypass of mandatory plan stages
# ---------------------------------------------------------------------------


def test_adhoc_clean_execution_spec_no_quick_fix_and_cannot_bypass_plan_stages() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 13, 0, tzinfo=UTC))
    ids = SeqIds(100)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    proj_scope = ScopeId(proj_id)
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    # Legacy 'quick-fix' profile is explicitly rejected
    with pytest.raises(ValidationFailed) as qf_exc:
        AdhocRequestInput(
            request_id="adhoc-legacy",
            title="Legacy quick-fix",
            instruction_text="Try quick-fix",
            profile="quick-fix",
        )
    assert qf_exc.value.code is ErrorCode.SCHEMA_INVALID

    with backend.uow(_meta(clock, 1)) as uow:
        # Clean ad-hoc run without any plan/revision
        run, bundle, tasks = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=proj_scope,
            request=AdhocRequestInput(
                request_id="adhoc-clean-1",
                title="Fix typo in README",
                instruction_text="Correct spelling in README.md",
                profile="executor",
                write_scope=("docs/README.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assert run.kind is RunKind.ADHOC
        assert run.plan_id is None
        assert run.revision_id is None
        assert bundle.spec_document["mode"] == "ad_hoc"
        assert bundle.spec_document["origin"]["source"] == "planner_adhoc"
        assert "quick-fix" not in str(bundle.spec_document)

        ready = schedule_ready_tasks(uow, run_id=run.id)
        assert ready == (tasks[0].id,)

        assign, _, _, assigned = claim_assignment(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        decision, _, _ = advance_task(
            uow,
            run_id=run.id,
            task_id=assigned.id,
            ids=ids,
            now=clock.now(),
            expected_state_version=assigned.row_version,
        )
        assert decision.action == "run_stage"
        assert assign.fencing_token == 1

        # Now start a planned run covering src/a/** with mandatory task P1.1.1
        plan_id = PlanId(ids.new_id())
        rev_id = RevisionId(ids.new_id())
        spec, meta, bindings = _sample_specification(
            plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
        )
        exec_spec = compile_revision_to_execution_spec(spec, meta)
        start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=exec_spec,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )

        # Negative test: overlapping ad-hoc write_scope cannot bypass mandatory plan stage
        with pytest.raises(Forbidden) as overlap_exc:
            run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=proj_scope,
                request=AdhocRequestInput(
                    request_id="bypass-1",
                    title="Sneaky edit",
                    instruction_text="Modify src/a/core.py directly",
                    profile="executor",
                    write_scope=("src/a/core.py",),
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert overlap_exc.value.details is not None
        assert overlap_exc.value.details["reason"] == "plan_stage_bypass"

        # Negative test: empty/undeclared write_scope on mutating ad-hoc is also blocked
        with pytest.raises(Forbidden) as undeclared_exc:
            run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=proj_scope,
                request=AdhocRequestInput(
                    request_id="bypass-2",
                    title="Undeclared write",
                    instruction_text="Edit anywhere",
                    profile="executor",
                    write_scope=(),
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert undeclared_exc.value.details is not None
        assert undeclared_exc.value.details["reason"] == "plan_stage_bypass"

        # Negative test: targeting an active plan task key via ad-hoc is blocked
        with pytest.raises(Forbidden) as key_exc:
            run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=proj_scope,
                request=AdhocRequestInput(
                    request_id="bypass-3",
                    title="Impersonate plan task",
                    instruction_text="Run P1.1/U1 as adhoc",
                    profile="executor",
                    work_kind="research",
                    task_key="P1.1/U1",
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert key_exc.value.details is not None
        assert key_exc.value.details["reason"] == "plan_stage_bypass"

        # Negative test: sneaky work_kind="research" with overlapping write_scope is still blocked
        with pytest.raises(Forbidden) as sneaky_exc:
            run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=proj_scope,
                request=AdhocRequestInput(
                    request_id="bypass-4",
                    title="Sneaky research write",
                    instruction_text="Try writing under research label",
                    profile="researcher",
                    work_kind="research",
                    write_scope=("src/a/core.py",),
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert sneaky_exc.value.details is not None
        assert sneaky_exc.value.details["reason"] == "plan_stage_bypass"

        # Read-only research ad-hoc with distinct task key is permitted
        ro_run, _, _ = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=proj_scope,
            request=AdhocRequestInput(
                request_id="research-ok",
                title="Read-only research",
                instruction_text="Inspect architecture",
                profile="researcher",
                work_kind="research",
                task_key="adhoc-research-1",
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assert ro_run.kind is RunKind.ADHOC
        uow.commit()


# ---------------------------------------------------------------------------
# 3. Standalone review (no dummy revision, no P1.1) + idempotency + tree immutability
# ---------------------------------------------------------------------------


def test_standalone_review_clean_execution_spec_without_dummy_revision_or_p1_1() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 14, 0, tzinfo=UTC))
    ids = SeqIds(200)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    proj_scope = ScopeId(proj_id)
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree_a = "sha256:" + "c" * 64
    tree_b = "sha256:" + "d" * 64

    req = ReviewRequestInput(
        request_id="rev-standalone-1",
        title="Security review of auth diff",
        target=ReviewTarget(
            repository="main-repo",
            base_ref="main",
            head_ref="feat/auth",
            tree_digest=tree_a,
        ),
        profile="security",
        focus_instructions="Check token verification",
        idempotency_key="idem-review-1",
    )

    with backend.uow(_meta(clock, 1)) as uow:
        run, bundle, rev_req, tasks = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=proj_scope,
            request=req,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assert run.kind is RunKind.REVIEW_REQUEST
        assert run.plan_id is None
        assert run.revision_id is None
        assert rev_req.plan_id is None
        assert rev_req.revision_id is None
        assert bundle.spec_document["mode"] == "review_only"
        assert tasks[0].display_key != "P1.1"
        assert tasks[0].declared_write_scope == ()
        assert tasks[0].profile == "security"

        # Idempotent replay returns the exact same run
        run_dup, _, _, _ = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=proj_scope,
            request=req,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assert run_dup.id == run.id

        # Reusing idempotency key with different target fails with IDEMPOTENCY_KEY_REUSED
        req_conflict = ReviewRequestInput(
            request_id="rev-standalone-2",
            title="Different review",
            target=ReviewTarget(repository="main-repo", working_tree=True, tree_digest=tree_b),
            profile="security",
            idempotency_key="idem-review-1",
        )
        with pytest.raises(Conflict) as idem_exc:
            request_review(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=proj_scope,
                request=req_conflict,
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert idem_exc.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED

        # Flows through orch_native.select_ready_tasks + decide_advance
        assert schedule_ready_tasks(uow, run_id=run.id) == (tasks[0].id,)
        _, _, _, assigned = claim_assignment(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        decision, _, _ = advance_task(
            uow,
            run_id=run.id,
            task_id=assigned.id,
            ids=ids,
            now=clock.now(),
            expected_state_version=assigned.row_version,
        )
        assert decision.action == "run_stage"
        assert decision.stage_id == "prepare"

        verdict = record_review_verdict(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            profile="security",
            verdict=ReviewVerdict.GREEN,
            tree_digest=tree_a,
            open_blockers=0,
            summary="Clean",
            ids=ids,
            now=clock.now(),
        )
        assert verify_review_tree_freshness(verdict, current_tree_digest=tree_a) is True
        assert verify_review_tree_freshness(verdict, current_tree_digest=tree_b) is False
        uow.commit()


# ---------------------------------------------------------------------------
# 4. Negative tests: stale fencing_token & late RecordStageResult
# ---------------------------------------------------------------------------


def test_stale_fencing_token_and_late_record_stage_result_rejected() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 15, 0, tzinfo=UTC))
    ids = SeqIds(300)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    w1 = WorkerId(ids.new_id())
    w2 = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    with backend.uow(_meta(clock, 1)) as uow:
        run, _, tasks = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="fence-1",
                title="Fenced task",
                instruction_text="Verify fencing",
                write_scope=("src/f.py",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assign1, _, _, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            worker_id=w1,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
            lease_ttl_seconds=60,
        )
        assert assign1.fencing_token == 1

        # Wrong fencing token rejected on heartbeat, begin_stage, record_stage_result
        for bad_token in (0, 2, 999):
            with pytest.raises(Conflict) as hb_exc:
                heartbeat_assignment(uow, assignment_id=assign1.id, fencing_token=bad_token, now=clock.now())
            assert hb_exc.value.code is ErrorCode.LEASE_LOST
            with pytest.raises(Conflict) as bs_exc:
                begin_stage(
                    uow,
                    assignment_id=assign1.id,
                    fencing_token=bad_token,
                    stage_id="execute",
                    stage_type="agent_step",
                    round_no=1,
                    ids=ids,
                    now=clock.now(),
                )
            assert bs_exc.value.code is ErrorCode.LEASE_LOST

        # Valid heartbeat + stage start
        heartbeat_assignment(
            uow, assignment_id=assign1.id, fencing_token=1, now=clock.now(), lease_ttl_seconds=60
        )
        begin_stage(
            uow,
            assignment_id=assign1.id,
            fencing_token=1,
            stage_id="execute",
            stage_type="agent_step",
            round_no=1,
            ids=ids,
            now=clock.now(),
        )
        uow.commit()

    # Advance past lease TTL; even BEFORE LeaseSweeper runs, late RecordStageResult is rejected!
    clock.advance(120)
    with backend.uow(_meta(clock, 2)) as uow:
        with pytest.raises(Conflict) as exp_exc:
            record_stage_result(
                uow,
                assignment_id=assign1.id,
                fencing_token=1,
                stage_id="execute",
                state=StageState.SUCCEEDED,
                now=clock.now(),
            )
        assert exp_exc.value.code is ErrorCode.LEASE_LOST

    # LeaseSweeper expires assignment #1 and increments fencing_epoch
    sweeper = LeaseSweeper(backend.uow, clock=clock, ids=ids)
    tick = sweeper.tick()
    assert tick.processed == 1

    # Late RecordStageResult from worker #1 after sweeper reclaim is rejected
    with backend.uow(_meta(clock, 3)) as uow:
        with pytest.raises(Conflict) as late_exc:
            record_stage_result(
                uow,
                assignment_id=assign1.id,
                fencing_token=1,
                stage_id="execute",
                state=StageState.SUCCEEDED,
                now=clock.now(),
            )
        assert late_exc.value.code is ErrorCode.LEASE_LOST

        # Stale fencing_token on fenced context finalization is also rejected with LEASE_LOST
        with pytest.raises(Conflict) as ctx_fence_exc:
            finalize_stage_context(
                uow,
                assignment_id=assign1.id,
                fencing_token=1,
                submission=PhaseBSubmission(
                    manifest_id=ContextManifestId(ids.new_id()),
                    draft_digest="sha256:" + "0" * 64,
                    estimator_id=ESTIMATOR_ID,
                    host_meta=(),
                    facts_meta={},
                    claimed_selection={},
                    rendered_prompt_digest="sha256:" + "0" * 64,
                    artifact_prompt_digest="sha256:" + "0" * 64,
                    prompt_file_version_id=FileVersionId(ids.new_id()),
                    finalized_at=clock.now().isoformat(),
                    expected_finalization_digest="sha256:" + "0" * 64,
                ),
                now=clock.now(),
            )
        assert ctx_fence_exc.value.code is ErrorCode.LEASE_LOST

        # Worker #2 reclaims with strictly higher fencing_token
        assign2, _, _, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            worker_id=w2,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
            lease_ttl_seconds=120,
        )
        assert assign2.fencing_token > assign1.fencing_token
        assert assign2.state is AssignmentState.ACTIVE

        begin_stage(
            uow,
            assignment_id=assign2.id,
            fencing_token=assign2.fencing_token,
            stage_id="execute",
            stage_type="agent_step",
            round_no=1,
            ids=ids,
            now=clock.now(),
        )
        record_stage_result(
            uow,
            assignment_id=assign2.id,
            fencing_token=assign2.fencing_token,
            stage_id="execute",
            state=StageState.SUCCEEDED,
            now=clock.now(),
            complete_assignment=True,
        )

        # Duplicate / late RecordStageResult after completion is rejected
        with pytest.raises(Conflict) as dup_exc:
            record_stage_result(
                uow,
                assignment_id=assign2.id,
                fencing_token=assign2.fencing_token,
                stage_id="execute",
                state=StageState.SUCCEEDED,
                now=clock.now(),
            )
        assert dup_exc.value.code is ErrorCode.LEASE_LOST
        uow.commit()


# ---------------------------------------------------------------------------
# 5. Context Phase-A & orch_native.verify_finalization (positive + negative)
# ---------------------------------------------------------------------------


def test_context_phase_a_and_verify_finalization_estimator_and_digest_rejection() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 16, 0, tzinfo=UTC))
    ids = SeqIds(400)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())

    # Phase-A server draft assembly uses orch_native.estimate_tokens
    with backend.uow(_meta(clock, 1)) as uow:
        draft_id = ContextManifestId(ids.new_id())
        draft = assemble_context_draft(
            uow,
            manifest_id=draft_id,
            workspace_id=ws_id,
            project_id=proj_id,
            blocks=(
                DraftBlockInput(
                    block_type=BlockType.SYSTEM_CONSTRAINTS,
                    budget_class=BudgetClass.CORE,
                    mandatory=True,
                    source_kind="spec",
                    source_ref="sys:0",
                    source_version="v1",
                    trust="system",
                    text="Always obey project policy.",
                ),
                DraftBlockInput(
                    block_type=BlockType.TASK_CONTRACT,
                    budget_class=BudgetClass.TASK,
                    mandatory=True,
                    source_kind="spec",
                    source_ref="task:0",
                    source_version="v1",
                    trust="system",
                    text="Implement bridge without duplication.",
                ),
            ),
            host_inputs=(
                HostInputRequest(request_id="hi:0", kind="repository_path", mount="repo", path="src/app.py"),
            ),
            created_at=clock.now(),
        )
        assert draft.state is ManifestState.DRAFT
        assert draft.estimator_id == ESTIMATOR_ID
        assert draft.manifest_document["blocks"][0]["tokens_estimate"] > 0
        summary = explain_context(uow, draft_id)
        assert summary["state"] == "draft"
        assert summary["block_count"] == 2
        uow.commit()

    # Golden Phase-B verification via real orch_native.verify_finalization
    fx = _golden_verify_finalization_fixture()
    golden_id = ContextManifestId(UUID(fx["stored_draft"]["id"]))
    prompt_fv_id = FileVersionId(UUID(fx["prompt_file_version_id"]))

    def _seed_golden(b: _TestBackend) -> None:
        with b.uow(_meta(clock, 2)) as u:
            u.repo(ContextManifestRepository).add(
                StoredContextManifest(
                    id=golden_id,
                    workspace_id=ws_id,
                    project_id=proj_id,
                    plan_id=None,
                    revision_id=None,
                    run_id=None,
                    task_id=None,
                    attempt_id=None,
                    state=ManifestState.DRAFT,
                    draft_digest=fx["draft_digest"],
                    estimator_id=ESTIMATOR_ID,
                    assembler_version=1,
                    total_limit=50_000,
                    manifest_document=copy.deepcopy(fx["stored_draft"]),
                    created_at=clock.now(),
                )
            )
            u.commit()

    def _build_submission(**overrides: Any) -> PhaseBSubmission:
        data: dict[str, Any] = {
            "manifest_id": golden_id,
            "draft_digest": fx["draft_digest"],
            "estimator_id": fx["estimator_id"],
            "host_meta": tuple(fx["host_meta"]),
            "facts_meta": fx["facts_meta"],
            "claimed_selection": fx["claimed_selection"],
            "rendered_prompt_digest": fx["rendered_prompt_digest"],
            "artifact_prompt_digest": fx["artifact_prompt_digest"],
            "prompt_file_version_id": prompt_fv_id,
            "finalized_at": fx["finalized_at"],
            "expected_finalization_digest": fx["expected_finalization_digest"],
            "store_host_content": fx["store_host_content"],
            "runtime_self_loaded": tuple(fx["runtime_self_loaded"]),
        }
        data.update(overrides)
        return PhaseBSubmission(**data)

    _seed_golden(backend)

    # Negative 1: estimator_id mismatch rejected by orch_native.verify_finalization
    with backend.uow(_meta(clock, 3)) as uow:
        with pytest.raises(ValidationFailed) as est_exc:
            finalize_context_manifest(uow, _build_submission(estimator_id="tiktoken-o200k"), now=clock.now())
        assert est_exc.value.code is ErrorCode.CONTEXT_MANIFEST_TAMPERED

    # Negative 2: draft_digest mismatch rejected by orch_native.verify_finalization
    with backend.uow(_meta(clock, 4)) as uow:
        with pytest.raises(ValidationFailed) as dd_exc:
            finalize_context_manifest(
                uow, _build_submission(draft_digest="sha256:" + "0" * 64), now=clock.now()
            )
        assert dd_exc.value.code is ErrorCode.CONTEXT_MANIFEST_TAMPERED

    # Negative 3: expected_finalization_digest mismatch rejected by orch_native.verify_finalization
    with backend.uow(_meta(clock, 5)) as uow:
        with pytest.raises(ValidationFailed) as fd_exc:
            finalize_context_manifest(
                uow, _build_submission(expected_finalization_digest="sha256:" + "9" * 64), now=clock.now()
            )
        assert fd_exc.value.code is ErrorCode.CONTEXT_MANIFEST_TAMPERED

    # Negative 4: rendered_prompt_digest != artifact_prompt_digest rejected
    with backend.uow(_meta(clock, 6)) as uow:
        with pytest.raises(ValidationFailed) as pd_exc:
            finalize_context_manifest(
                uow, _build_submission(artifact_prompt_digest="sha256:" + "8" * 64), now=clock.now()
            )
        assert pd_exc.value.code is ErrorCode.CONTEXT_MANIFEST_TAMPERED

    # Negative 5: tampered claimed_selection rejected
    bad_selection = copy.deepcopy(fx["claimed_selection"])
    bad_selection["total_tokens"] = 99999
    with backend.uow(_meta(clock, 7)) as uow:
        with pytest.raises(ValidationFailed) as sel_exc:
            finalize_context_manifest(
                uow, _build_submission(claimed_selection=bad_selection), now=clock.now()
            )
        assert sel_exc.value.code is ErrorCode.CONTEXT_MANIFEST_TAMPERED

    # Positive: valid submission verified by orch_native.verify_finalization and persisted
    with backend.uow(_meta(clock, 8)) as uow:
        finalized, verified = finalize_context_manifest(uow, _build_submission(), now=clock.now())
        assert finalized.state is ManifestState.FINAL
        assert finalized.finalization_digest == fx["expected_finalization_digest"]
        assert verified.finalization_digest == fx["expected_finalization_digest"]
        assert len(finalized.host_rows) == 1
        assert get_context_manifest(uow, golden_id).state is ManifestState.FINAL

        # Re-finalization is rejected
        with pytest.raises(PreconditionFailed) as refinal_exc:
            finalize_context_manifest(uow, _build_submission(), now=clock.now())
        assert refinal_exc.value.code is ErrorCode.CONTEXT_CONFLICT
        uow.commit()


# ---------------------------------------------------------------------------
# 6. Runtimes registry & orch_native.route_role
# ---------------------------------------------------------------------------


def test_runtimes_host_registry_and_orch_native_route_role() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 17, 0, tzinfo=UTC))
    ids = SeqIds(500)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    host_id = HostId(ids.new_id())

    catalog = ModelCatalog(
        catalog_version="1",
        digest="sha256:" + "a" * 64,
        runtimes={
            "codex": RuntimeCatalogSection(
                runtime_id="codex",
                class_selectors={"implementation": ("gpt-5-codex",)},
                effort_selectors={"low": "low", "medium": "medium", "high": "high"},
                models=(
                    ModelEntry(
                        id="gpt-5-codex",
                        runtime_id="codex",
                        classes=frozenset({ModelClass.IMPLEMENTATION, ModelClass.FRONTIER}),
                        context_window_tokens=200_000,
                        status=ModelStatus.CONFIRMED,
                    ),
                ),
            )
        },
    )

    with backend.uow(_meta(clock, 1)) as uow:
        uow.repo(ModelCatalogRepository).save_active(ws_id, catalog)
        record_host_runtimes(
            uow,
            workspace_id=ws_id,
            host_id=host_id,
            records=(
                HostRuntimeRecord(
                    workspace_id=ws_id,
                    host_id=host_id,
                    runtime_id="codex",
                    adapter_version="1.0.0",
                    auth_state="ok",
                    binary_version="0.99",
                    reported_at=clock.now(),
                    capabilities=("headless_execution", "structured_result"),
                ),
            ),
            model_availability=(
                HostModelAvailability(
                    workspace_id=ws_id,
                    host_id=host_id,
                    runtime_id="codex",
                    model_id="gpt-5-codex",
                    effort="medium",
                    available=True,
                    observed_at=clock.now(),
                ),
            ),
        )
        record_capability_verification(
            uow,
            verification_id=ids.new_id(),
            workspace_id=ws_id,
            host_id=host_id,
            runtime_id="codex",
            adapter_version="1.0.0",
            capability=Capability.CONFIG_ISOLATION,
            status=CapabilityStatus.NATIVE,
            verified_at=clock.now(),
        )
        set_project_runtime_policy(
            uow,
            ProjectRuntimePolicy(
                workspace_id=ws_id,
                project_id=proj_id,
                allowed_runtimes=("codex",),
                preferred_runtimes=("codex",),
                required_capabilities=frozenset({Capability.HEADLESS_EXECUTION}),
            ),
        )

        decision = explain_routing(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            host_id=host_id,
            request=RouteRequest(
                role="executor",
                required_capabilities=frozenset(
                    {Capability.HEADLESS_EXECUTION, Capability.STRUCTURED_RESULT}
                ),
                model_class=ModelClass.IMPLEMENTATION,
                effort=Effort.MEDIUM,
                admission=RouteAdmission(
                    requested="new_implementation",
                    operation="new_implementation",
                    min_class=ModelClass.IMPLEMENTATION,
                    min_effort=Effort.MEDIUM,
                    required_capabilities=(Capability.HEADLESS_EXECUTION,),
                ),
            ),
        )
        assert decision.runtime_id == "codex"
        assert decision.model == "gpt-5-codex"
        assert decision.context_window_tokens == 200_000

        # Negative: requesting unverified sandbox_native capability fails closed via orch_native.route_role
        with pytest.raises(CapabilityUnavailable):
            explain_routing(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                host_id=host_id,
                request=RouteRequest(
                    role="executor",
                    required_capabilities=frozenset({Capability.SANDBOX_NATIVE}),
                    model_class=ModelClass.IMPLEMENTATION,
                    effort=Effort.MEDIUM,
                ),
            )
        uow.commit()


# ---------------------------------------------------------------------------
# 7. Carry-forward, budgets, inbox, pause/resume
# ---------------------------------------------------------------------------


def test_carry_forward_budgets_inbox_and_pause_resume() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 18, 0, tzinfo=UTC))
    ids = SeqIds(600)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev1_id = RevisionId(ids.new_id())
    rev2_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())

    spec1, meta1, bindings1 = _sample_specification(
        plan_id=plan_id, revision_id=rev1_id, ids=ids, now=clock.now()
    )
    # Build revision 2 reusing exact entity IDs for P1.1/U1 (unchanged) and changing P1.1/U2 write_scope
    spec2, meta2, bindings2 = _sample_specification(
        plan_id=plan_id,
        revision_id=rev2_id,
        ids=ids,
        now=clock.now(),
        u2_scope="src/changed/**",
        u1_id_override=bindings1["P1.1/U1"][0],
        u2_id_override=bindings1["P1.1/U2"][0],
        item_id_override=bindings1["P1.1"][0],
        revision_no=2,
    )

    with backend.uow(_meta(clock, 1)) as uow:
        run1, _, tasks1 = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev1_id,
            spec=compile_revision_to_execution_spec(spec1, meta1),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings1,
        )
        run2, _, tasks2 = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev2_id,
            spec=compile_revision_to_execution_spec(spec2, meta2),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings2,
        )
        t1_by_key = {t.display_key: t for t in tasks1}
        t2_by_key = {t.display_key: t for t in tasks2}

        # Mark rev1 tasks accepted with verified output digests
        task_repo = uow.repo(RunTaskRepository)
        for key in ("P1.1/U1", "P1.1/U2"):
            t = t1_by_key[key]
            task_repo.save(
                replace(
                    t,
                    status=TaskStatus.ACCEPTED,
                    output_digest="sha256:" + "e" * 64,
                    row_version=t.row_version + 1,
                ),
                expected_version=t.row_version,
            )

        # Unchanged task P1.1/U1 carries forward cleanly
        cf = carry_forward_task_result(
            uow,
            source_task_id=t1_by_key["P1.1/U1"].id,
            target_task_id=t2_by_key["P1.1/U1"].id,
            ids=ids,
            now=clock.now(),
        )
        assert cf.output_digest == "sha256:" + "e" * 64
        assert task_repo.get(t2_by_key["P1.1/U1"].id).status is TaskStatus.ACCEPTED

        # Modified task P1.1/U2 (changed write_scope) cannot be carried forward
        with pytest.raises(PreconditionFailed) as cf_exc:
            carry_forward_task_result(
                uow,
                source_task_id=t1_by_key["P1.1/U2"].id,
                target_task_id=t2_by_key["P1.1/U2"].id,
                ids=ids,
                now=clock.now(),
            )
        assert cf_exc.value.code is ErrorCode.NOT_ACCEPTABLE

        # Budgets: reserve, consume, and exhaust
        uow.repo(BudgetRepository).add_account(
            BudgetAccount(
                id=ids.new_id(),
                workspace_id=ws_id,
                project_id=proj_id,
                run_id=run2.id,
                max_tokens=1000,
                used_tokens=0,
                reserved_tokens=0,
                max_cost_microusd=500_000,
                used_cost_microusd=0,
                reserved_cost_microusd=0,
            )
        )
        _, res = reserve_budget(
            uow,
            run_id=run2.id,
            task_id=t2_by_key["P1.1/U2"].id,
            tokens=600,
            cost_microusd=100_000,
            ids=ids,
            now=clock.now(),
        )
        consume_budget(
            uow,
            run_id=run2.id,
            tokens=1000,
            cost_microusd=100_000,
            release_reservation_id=res.id,
            released_tokens=600,
            released_cost_microusd=100_000,
        )
        with pytest.raises(PreconditionFailed) as bud_exc:
            reserve_budget(
                uow,
                run_id=run2.id,
                task_id=t2_by_key["P1.1/U2"].id,
                tokens=1,
                cost_microusd=0,
                ids=ids,
                now=clock.now(),
            )
        assert bud_exc.value.code is ErrorCode.BUDGET_EXHAUSTED
        # Exhausted budget blocks scheduling
        assert schedule_ready_tasks(uow, run_id=run2.id) == ()

        # Inbox decision request + answer
        req = open_decision_request(
            uow,
            run_id=run1.id,
            task_id=t1_by_key["P1.1/U1"].id,
            prompt="Approve schema change?",
            options=("retry_stage", "fail"),
            ids=ids,
            now=clock.now(),
        )
        assert req.status is DecisionRequestStatus.OPEN
        answered_req, answer = answer_decision_request(
            uow,
            request_id=req.id,
            answered_by=actor_id,
            chosen_option="retry_stage",
            rationale="Proceed",
            ids=ids,
            now=clock.now(),
        )
        assert answered_req.status is DecisionRequestStatus.ANSWERED
        assert answer.chosen_option == "retry_stage"
        assert task_repo.get(t1_by_key["P1.1/U1"].id).status is TaskStatus.READY

        # Pause & resume
        paused = pause_run(uow, run_id=run1.id, now=clock.now())
        assert paused.status is RunStatus.PAUSED
        assert schedule_ready_tasks(uow, run_id=run1.id) == ()
        resumed = resume_run(uow, run_id=run1.id, now=clock.now())
        assert resumed.status is RunStatus.RUNNING
        uow.commit()


# ---------------------------------------------------------------------------
# 8. Project hooks: plan_guard, review_gate, session_context, run_report
# ---------------------------------------------------------------------------


def test_project_hooks_plan_guard_review_gate_session_context_and_run_report() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 19, 0, tzinfo=UTC))
    ids = SeqIds(700)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    tree_ok = "sha256:" + "5" * 64
    tree_changed = "sha256:" + "6" * 64

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )

    with backend.uow(_meta(clock, 1)) as uow:
        run, _, tasks = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=compile_revision_to_execution_spec(spec, meta),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )

        # plan_guard blocks reserved .planner/** (including ./ prefix) and active plan write_scope
        d_reserved = check_plan_guard(
            uow, project_id=proj_id, target_paths=("./.planner/state.json",), mode=HookMode.STRICT
        )
        assert d_reserved.verdict is HookVerdict.DENY
        assert d_reserved.reason_code == "MANAGED_FILE"

        d_bypass = check_plan_guard(
            uow, project_id=proj_id, target_paths=("src/a/module.py",), mode=HookMode.STRICT
        )
        assert d_bypass.verdict is HookVerdict.DENY
        assert d_bypass.reason_code == "PLAN_STAGE_BYPASS"

        # Owning planned run itself is allowed
        d_owner = check_plan_guard(
            uow,
            project_id=proj_id,
            target_paths=("src/a/module.py",),
            mode=HookMode.STRICT,
            caller_run_id=run.id,
        )
        assert d_owner.verdict is HookVerdict.ALLOW

        # review_gate denies before review and after tree drift; allows when fresh green review exists
        rg_missing = check_review_gate(uow, run_id=run.id, current_tree_digest=tree_ok)
        assert rg_missing.verdict is HookVerdict.DENY
        assert rg_missing.reason_code == "REVIEW_RECEIPT_STALE"

        record_review_verdict(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            profile="reviewer",
            verdict=ReviewVerdict.GREEN,
            tree_digest=tree_ok,
            open_blockers=0,
            summary="OK",
            ids=ids,
            now=clock.now(),
        )
        assert check_review_gate(uow, run_id=run.id, current_tree_digest=tree_ok).verdict is HookVerdict.ALLOW
        assert (
            check_review_gate(uow, run_id=run.id, current_tree_digest=tree_changed).verdict
            is HookVerdict.DENY
        )

        # session_context & run_report
        ctx_dec = render_session_context(uow, project_id=proj_id, project_slug="demo-proj")
        assert ctx_dec.verdict is HookVerdict.CONTEXT
        assert ctx_dec.additional_context is not None
        assert len(ctx_dec.additional_context.encode("utf-8")) <= MAX_SESSION_CONTEXT_BYTES
        assert "demo-proj" in ctx_dec.additional_context

        report = generate_run_report(uow, run_id=run.id)
        assert report.run_id == str(run.id)
        assert report.total_tasks == len(tasks)
        assert report.green_reviews == 1

        # Host hook delegation via orch_native.evaluate_host_policy(kind="hook")
        host_hook = evaluate_host_hook(
            event={"event_kind": "pre_shell", "command": "git push --force origin main", "cwd": "/repo"},
            surface="lifecycle.git_guardrails",
            mode=HookMode.STRICT,
            context={
                "git_violation": True,
                "git_reason": "GIT_FORCE_PUSH",
                "git_message": "Force push blocked.",
            },
        )
        assert host_hook["verdict"] == "deny"
        uow.commit()


# ---------------------------------------------------------------------------
# 9. Background services: Autopilot, LeaseSweeper, StallDetector, TimeoutEnforcer, Janitor, OutboxRelay
# ---------------------------------------------------------------------------


def test_background_services_and_service_runner() -> None:
    clock = FakeClock(datetime(2026, 12, 15, 20, 0, tzinfo=UTC))
    ids = SeqIds(800)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    with backend.uow(_meta(clock, 1)) as uow:
        run_ready, _, _ = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="bg-ready",
                title="Ready task",
                instruction_text="Run via autopilot",
                write_scope=("docs/a.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        run_stall, _, stall_tasks = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="bg-stall",
                title="Stalled task",
                instruction_text="Will stall and timeout",
                write_scope=("docs/b.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            deadline_at=clock.now() + timedelta(seconds=300),
        )
        claim_assignment(
            uow,
            run_id=run_stall.id,
            task_id=stall_tasks[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
            lease_ttl_seconds=1000,
        )
        uow.commit()

    # Autopilot finds ready tasks via orch_native.select_ready_tasks
    autopilot = Autopilot(backend.uow, clock=clock, ids=ids, projects=lambda: (proj_id,))
    assert autopilot.tick().processed == 1
    assert run_ready.status is RunStatus.RUNNING

    # Advance clock past stall & deadline thresholds
    clock.advance(700)
    stall_detector = StallDetector(backend.uow, clock=clock, ids=ids, stall_after_seconds=600)
    assert stall_detector.tick().processed == 1

    timeout_enforcer = TimeoutEnforcer(backend.uow, clock=clock, ids=ids)
    assert timeout_enforcer.tick().processed == 1
    with backend.uow(_meta(clock, 2), readonly=True) as uow:
        assert uow.repo(RunRepository).get(run_stall.id).status is RunStatus.FAILED

    # JanitorService + build_janitor_tasks
    class _CountingTask:
        def __init__(self, name: str, count: int) -> None:
            self.name = name
            self._count = count

        def run(self) -> int:
            return self._count

    janitor_tasks = build_janitor_tasks(
        enabled_modules=("artifacts", "policy"),
        idempotency_gc=_CountingTask("idempotency_gc", 2),
        staging_gc=_CountingTask("staging_gc", 3),
        intent_expiry=_CountingTask("intent_expiry", 1),
    )
    janitor = JanitorService(janitor_tasks, log=StructLogger("test.janitor"))
    assert janitor.tick().processed == 6

    # OutboxRelayService
    class _FakeRelayPass:
        def run_once(self) -> Mapping[str, int]:
            return {"delivered": 4}

    relay = OutboxRelayService(_FakeRelayPass())
    relay_tick = relay.tick()
    assert relay_tick.processed == 4
    assert relay_tick.next_delay_seconds == 0.0

    # ServiceRunner lifecycle start -> health -> stop
    runner = ServiceRunner(
        (relay,),
        intervals={"outbox_relay": 0.05},
        clock=clock,
        log=StructLogger("test.runner"),
    )
    runner.start()
    runner.stop(timeout_seconds=5.0)
    assert "outbox_relay" in runner.health()


# ---------------------------------------------------------------------------
# 10. Strict SQL FKs, offline Postgres adapters, zero duplication & fail-closed
# ---------------------------------------------------------------------------


def test_sql_baseline_strict_fks_offline_pg_adapters_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[2]
    baseline_sql = (
        root / "src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql"
    ).read_text(encoding="utf-8")

    for required_fragment in (
        "CREATE SCHEMA planner_runtimes;",
        "CREATE SCHEMA planner_execution;",
        "CREATE SCHEMA planner_context;",
        "ck_runs__plan_binding",
        ("fk_runs__plans FOREIGN KEY (workspace_id, project_id, plan_id) REFERENCES planner_planning.plans"),
        (
            "fk_runs__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) "
            "REFERENCES planner_planning.plan_revisions"
        ),
        (
            "fk_run_tasks__revision_members FOREIGN KEY "
            "(workspace_id, plan_id, revision_id, spec_entity_id, spec_entity_kind) "
            "REFERENCES planner_planning.revision_members"
        ),
        (
            "fk_check_executions__check_specs FOREIGN KEY (revision_id, check_spec_id) "
            "REFERENCES planner_planning.check_specs"
        ),
        (
            "fk_review_requests__plans FOREIGN KEY (workspace_id, project_id, plan_id) "
            "REFERENCES planner_planning.plans"
        ),
        (
            "fk_review_requests__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) "
            "REFERENCES planner_planning.plan_revisions"
        ),
        (
            "fk_acceptance_decisions__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) "
            "REFERENCES planner_planning.plan_revisions"
        ),
        (
            "fk_context_manifests__plans FOREIGN KEY (workspace_id, project_id, plan_id) "
            "REFERENCES planner_planning.plans"
        ),
        (
            "fk_context_manifests__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) "
            "REFERENCES planner_planning.plan_revisions"
        ),
        (
            "fk_assignment_leases__assignments FOREIGN KEY (assignment_id, fencing_token) "
            "REFERENCES planner_execution.assignments(id, fencing_token)"
        ),
        "tg_execution_bundles__immutable",
    ):
        assert required_fragment in baseline_sql, f"missing SQL contract fragment: {required_fragment}"

    # Offline Postgres adapter row mapping smoke test
    if importlib.util.find_spec("psycopg") is None:

        class _StubJsonb:
            def __init__(self, obj: object, dumps: Any = json.dumps) -> None:
                self.obj = obj
                self.dumps = dumps

        psycopg_mod = ModuleType("psycopg")
        psycopg_types = ModuleType("psycopg.types")
        psycopg_types_json = ModuleType("psycopg.types.json")
        psycopg_errors = ModuleType("psycopg.errors")
        cast("Any", psycopg_mod).Connection = object
        cast("Any", psycopg_mod).Error = Exception
        cast("Any", psycopg_types_json).Jsonb = _StubJsonb
        cast("Any", psycopg_types).json = psycopg_types_json
        cast("Any", psycopg_mod).types = psycopg_types
        cast("Any", psycopg_mod).errors = psycopg_errors
        for name, mod in (
            ("psycopg", psycopg_mod),
            ("psycopg.types", psycopg_types),
            ("psycopg.types.json", psycopg_types_json),
            ("psycopg.errors", psycopg_errors),
        ):
            monkeypatch.setitem(sys.modules, name, mod)
        for stale in list(sys.modules):
            if stale.startswith("planner.adapters.postgres"):
                monkeypatch.delitem(sys.modules, stale, raising=False)

    from planner.adapters.postgres.context import PostgresContextManifestRepository
    from planner.adapters.postgres.execution import PostgresRunRepository
    from planner.adapters.postgres.runtimes import PostgresHostRuntimeRepository

    now = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
    ids = SeqIds(900)
    run_id = RunId(ids.new_id())
    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    scope_id = ScopeId(proj_id)
    actor_id = PrincipalId(ids.new_id())
    host_id = HostId(ids.new_id())
    manifest_id = ContextManifestId(ids.new_id())

    class _FakeCursor:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows
            self.executed: list[str] = []

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str, params: object = None) -> None:
            self.executed.append(sql)

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

    class _FakeConn:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def cursor(self) -> _FakeCursor:
            return _FakeCursor(self._rows)

    run_row = (
        run_id,
        ws_id,
        proj_id,
        scope_id,
        "adhoc",
        "running",
        None,
        None,
        "adhoc-1",
        "sha256:" + "a" * 64,
        actor_id,
        now,
        now,
        False,
        1,
        None,
        None,
        None,
        1,
    )
    pg_run = PostgresRunRepository(cast("Any", _FakeConn([run_row]))).get(run_id)
    assert pg_run.id == run_id
    assert pg_run.kind is RunKind.ADHOC

    manifest_row = (
        manifest_id,
        ws_id,
        proj_id,
        None,
        None,
        run_id,
        None,
        None,
        "draft",
        "sha256:" + "b" * 64,
        ESTIMATOR_ID,
        1,
        50_000,
        {"id": str(manifest_id), "state": "draft"},
        {},
        [],
        None,
        None,
        None,
        now,
        None,
        1,
    )
    pg_manifest = PostgresContextManifestRepository(cast("Any", _FakeConn([manifest_row]))).get(manifest_id)
    assert pg_manifest.id == manifest_id
    assert pg_manifest.estimator_id == ESTIMATOR_ID

    rt_row = (ws_id, host_id, "codex", "1.0.0", "ok", "0.99", ["headless_execution"], now)
    pg_rts = PostgresHostRuntimeRepository(cast("Any", _FakeConn([rt_row]))).for_host(ws_id, host_id)
    assert len(pg_rts) == 1
    assert pg_rts[0].runtime_id == "codex"


def test_fail_closed_when_orch_native_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """All three orch-py bridges fail closed with CAPABILITY_UNAVAILABLE when orch_native is missing."""
    now = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)

    def _missing_orch(name: str) -> Any:
        if name == "orch_native":
            raise ModuleNotFoundError("No module named 'orch_native'")
        return importlib.import_module(name)

    monkeypatch.setattr(execution_bridge, "import_module", _missing_orch)
    monkeypatch.setattr(context_bridge, "import_module", _missing_orch)
    monkeypatch.setattr(runtimes_bridge, "import_module", _missing_orch)

    with pytest.raises(CapabilityUnavailable) as e1:
        execution_bridge.select_ready_tasks({"run_status": "running", "max_units": 1, "tasks": []})
    assert e1.value.code is ErrorCode.CAPABILITY_UNAVAILABLE

    with pytest.raises(CapabilityUnavailable) as e2:
        execution_bridge.decide_advance(
            state={}, workflow={}, policy={}, now=now.isoformat(), expected_state_version=1
        )
    assert e2.value.code is ErrorCode.CAPABILITY_UNAVAILABLE

    with pytest.raises(CapabilityUnavailable) as e3:
        context_bridge.verify_finalization({})
    assert e3.value.code is ErrorCode.CAPABILITY_UNAVAILABLE

    with pytest.raises(CapabilityUnavailable) as e4:
        runtimes_bridge.route_role_raw({}, {}, {}, {}, {}, [])
    assert e4.value.code is ErrorCode.CAPABILITY_UNAVAILABLE
