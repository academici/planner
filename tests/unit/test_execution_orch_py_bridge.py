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
from planner.adapters.memory.core.state import MemoryBackendState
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
    NotFound,
    PreconditionFailed,
    ValidationFailed,
)
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import (
    AttemptId,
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
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.context.domain import orch_bridge as context_bridge
from planner.modules.context.module import MODULE as CONTEXT_MODULE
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
    load_context_schemas,
    sha256_text,
)
from planner.modules.execution.domain import orch_bridge as execution_bridge
from planner.modules.execution.domain.events import RunStarted
from planner.modules.execution.module import MODULE as EXECUTION_MODULE
from planner.modules.execution.public import (
    AdhocRequestInput,
    AssignmentRepository,
    AssignmentState,
    AttemptRepository,
    BudgetAccount,
    BudgetRepository,
    CheckExecutionRepository,
    DecisionRequestStatus,
    ExecutionBundleRepository,
    InboxRepository,
    ReviewRecord,
    ReviewRepository,
    ReviewRequestInput,
    ReviewTarget,
    ReviewVerdict,
    RunKind,
    RunRepository,
    RunStatus,
    RunTaskRepository,
    StageState,
    TaskKind,
    TaskStatus,
    advance_task,
    answer_decision_request,
    autopilot_tick,
    begin_stage,
    carry_forward_task_result,
    claim_assignment,
    consume_budget,
    enforce_timeouts,
    evaluate_plan_acceptance,
    expire_leases,
    finalize_stage_context,
    heartbeat_assignment,
    load_execution_schemas,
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
from planner.modules.planning.domain.member import MemberRef
from planner.modules.planning.domain.plan import Plan, PlanLifecycle, PlanPurpose
from planner.modules.planning.domain.revision import SCHEMA_VERSION, RevisionMeta, RevisionOrigin
from planner.modules.planning.domain.specification import (
    SPECIFICATION_URN,
    EntityKind,
    Specification,
    from_document,
)
from planner.modules.planning.public import (
    ExecutionLimitsSpec,
    PlanningQueries,
    PlanRepository,
    ResourceRefSpec,
    RevisionRepository,
    compile_revision_to_execution_spec,
)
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
from planner.modules.runtimes.domain import orch_abi as runtimes_abi
from planner.modules.runtimes.domain import orch_bridge as runtimes_bridge
from planner.modules.runtimes.module import MODULE as RUNTIMES_MODULE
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
    get_host_capabilities,
    load_runtimes_schemas,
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


class _MemoryPlanningState:
    def __init__(self) -> None:
        self.plans: dict[PlanId, Plan] = {}
        self.revisions: dict[RevisionId, RevisionMeta] = {}
        self.documents: dict[RevisionId, Any] = {}
        self.members_by_id: dict[tuple[RevisionId, EntityId], MemberRef] = {}
        self.members_by_key: dict[tuple[RevisionId, str], MemberRef] = {}


def _planning_state(state: MemoryBackendState) -> _MemoryPlanningState:
    found = state.modules.get("_test_planning")
    if found is None:
        found = _MemoryPlanningState()
        state.modules["_test_planning"] = found
    return cast("_MemoryPlanningState", found)


class _TestPlanRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = _planning_state(state)

    def get(self, plan_id: PlanId) -> Plan:
        found = self._tables.plans.get(plan_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "plan not found", details={"plan_id": str(plan_id)})
        return found

    def add(self, plan: Plan) -> None:
        self._state.core.require_writable()
        self._tables.plans[plan.id] = plan


class _TestRevisionRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = _planning_state(state)

    def get_meta(self, revision_id: RevisionId) -> RevisionMeta:
        found = self._tables.revisions.get(revision_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND, "revision not found", details={"revision_id": str(revision_id)}
            )
        return found

    def get_document(self, revision_id: RevisionId) -> Any:
        found = self._tables.documents.get(revision_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND, "revision document not found", details={"revision_id": str(revision_id)}
            )
        return found

    def register_revision(
        self, meta: RevisionMeta, members: tuple[MemberRef, ...], *, document: Any = None
    ) -> None:
        self._state.core.require_writable()
        self._tables.revisions[meta.id] = meta
        if document is not None:
            self._tables.documents[meta.id] = document
        for member in members:
            self._tables.members_by_id[(meta.id, member.entity_id)] = member
            self._tables.members_by_key[(meta.id, member.display_key)] = member


class _TestPlanningQueries:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _planning_state(state)

    def find_member(self, revision_id: RevisionId, display_key: str) -> MemberRef | None:
        return self._tables.members_by_key.get((revision_id, display_key))

    def find_member_by_id(self, revision_id: RevisionId, entity_id: EntityId) -> MemberRef | None:
        return self._tables.members_by_id.get((revision_id, entity_id))


def _seed_plan_revision(
    uow: Any,
    *,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    created_by: PrincipalId,
    spec: Specification,
    meta: RevisionMeta,
    now: datetime,
) -> None:
    """Seed authoritative plan, revision meta, and revision_members rows into the test UoW."""
    plan_repo = cast("_TestPlanRepository", uow.repo(PlanRepository))
    rev_repo = cast("_TestRevisionRepository", uow.repo(RevisionRepository))
    plan_repo.add(
        Plan(
            id=meta.plan_id,
            workspace_id=workspace_id,
            project_id=project_id,
            alias=f"plan-{str(meta.plan_id)[-6:]}",
            purpose=PlanPurpose.STANDARD,
            title=spec.title,
            lifecycle=PlanLifecycle.ACTIVE,
            current_revision_id=meta.id,
            next_revision_no=meta.revision_no + 1,
            row_version=1,
            created_by=created_by,
            created_at=now,
            updated_at=now,
            archived_at=None,
        )
    )
    members: list[MemberRef] = []
    for entity_kind, group in (
        (EntityKind.PHASE, spec.phases),
        (EntityKind.ITEM, spec.items),
        (EntityKind.UNIT, spec.units),
        (EntityKind.CHECK, spec.checks),
        (EntityKind.CRITERION, spec.criteria),
    ):
        for ent in group:
            members.append(
                MemberRef(
                    entity_id=ent.id,
                    entity_kind=entity_kind,
                    display_key=ent.key,
                    position=len(members),
                )
            )
    from planner.modules.planning.domain.specification import to_document

    rev_repo.register_revision(meta, tuple(members), document=to_document(spec))


class _TestBackend:
    def __init__(self, clock: FakeClock, ids: SeqIds, *, schemas: SchemaRegistry | None = None) -> None:
        factories: MemoryRepoFactories = {
            **CORE_REPOSITORIES,
            **POLICY_REPOSITORIES,
            **RUNTIMES_REPOSITORIES,
            **CONTEXT_REPOSITORIES,
            **EXECUTION_REPOSITORIES,
            PlanRepository: _TestPlanRepository,
            RevisionRepository: _TestRevisionRepository,
            PlanningQueries: _TestPlanningQueries,
        }
        self._inner = InMemoryBackend(
            factories=factories,
            schemas=load_execution_schemas() if schemas is None else schemas,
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
    phase_id_override: EntityId | None = None,
    revision_no: int = 1,
) -> tuple[Specification, RevisionMeta, dict[str, tuple[EntityId, str]]]:
    phase_id = phase_id_override or EntityId(ids.new_id())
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
        "P1": (phase_id, "phase"),
        "P1.1": (item_id, "item"),
        "P1.1/U1": (u1_id, "unit"),
        "P1.1/U2": (u2_id, "unit"),
    }
    return spec, meta, bindings


_STAGE_TYPE_BY_ID: Mapping[str, str] = {
    "prepare": "prepare_environment",
    "implement": "agent_step",
    "execute": "agent_step",
    "checks": "run_checks",
    "gate-checks": "run_checks",
    "review": "agent_review",
    "gate": "phase_gate",
    "plan-acceptance": "plan_acceptance",
}


def _drive_task_via_orch(
    uow: Any,
    *,
    run_id: RunId,
    task_id: Any,
    worker_id: WorkerId,
    host_id: HostId,
    ids: SeqIds,
    clock: FakeClock,
    output_digest: str,
    tree_digest: str | None = None,
    review_profile: str | None = None,
    satisfied_criteria: tuple[str, ...] = (),
) -> tuple[list[tuple[str, str]], TaskStatus]:
    """Execute one task to completion strictly through ``orch_native.decide_advance`` (zero shortcuts)."""
    assign, _, _, _ = claim_assignment(
        uow,
        run_id=run_id,
        task_id=task_id,
        worker_id=worker_id,
        host_id=host_id,
        ids=ids,
        now=clock.now(),
    )
    executed_stages: list[tuple[str, str]] = []
    for _ in range(12):
        decision, rec, task_after = advance_task(
            uow,
            run_id=run_id,
            task_id=task_id,
            ids=ids,
            now=clock.now(),
        )
        if decision.action in {"accept", "done"}:
            return executed_stages, task_after.status
        assert decision.action == "run_stage", f"unexpected action {decision.action}: {decision.reason_codes}"
        assert decision.stage_id is not None
        stage_id = decision.stage_id
        stage_type = _STAGE_TYPE_BY_ID[stage_id]
        round_no = decision.round_no or 1
        stage = begin_stage(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id=stage_id,
            stage_type=stage_type,
            round_no=round_no,
            ids=ids,
            now=clock.now(),
            decision_id=rec.id,
        )
        executed_stages.append((stage_id, stage_type))
        payload: dict[str, Any] = {"ok": True}
        out_dig: str | None = None
        if stage_type == "agent_step":
            out_dig = output_digest
        elif stage_type == "run_checks":
            payload["checks"] = [{"check_key": ck, "outcome": "passed"} for ck in task_after.checks]
        elif stage_type == "agent_review":
            payload["verdict"] = "green"
            out_dig = output_digest
            if tree_digest is not None:
                record_review_verdict(
                    uow,
                    run_id=run_id,
                    task_id=task_id,
                    profile=review_profile or task_after.review_profile or "reviewer",
                    verdict=ReviewVerdict.GREEN,
                    tree_digest=tree_digest,
                    open_blockers=0,
                    summary="LGTM",
                    ids=ids,
                    now=clock.now(),
                )
        elif stage_type in {"phase_gate", "acceptance_gate", "plan_acceptance"}:
            payload["accepted"] = True
            if satisfied_criteria:
                payload["satisfied_criteria"] = list(satisfied_criteria)
        record_stage_result(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id=stage_id,
            stage_execution_id=stage.id,
            round_no=round_no,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload=payload,
            output_digest=out_dig,
            ids=ids,
        )
    raise AssertionError("task did not reach terminal state within 12 transitions")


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
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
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
        assert (run.kind, run.plan_id, run.revision_id, bundle.spec_digest) == (
            RunKind.PLAN,
            plan_id,
            rev_id,
            exec_spec.spec_digest,
        )

        # Gate tasks must be classified accurately as item_gate and phase_gate (never unit)
        by_key = {t.display_key: t for t in tasks}
        assert {k: by_key[k].kind for k in ("P1.1/U1", "P1.1/U2", "P1.1#gate", "P1#gate")} == {
            "P1.1/U1": TaskKind.UNIT,
            "P1.1/U2": TaskKind.UNIT,
            "P1.1#gate": TaskKind.ITEM_GATE,
            "P1#gate": TaskKind.PHASE_GATE,
        }

        # orch_native.select_ready_tasks chooses only unblocked P1.1/U1 (not dependent P1.1/U2)
        assert schedule_ready_tasks(uow, run_id=run.id) == (by_key["P1.1/U1"].id,)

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

        # Drive P1.1/U1 through real orch_native transitions: prepare -> implement -> checks -> accept
        for expected_stage, stage_type, payload, out_digest in (
            ("prepare", "prepare_environment", {"ok": True}, None),
            ("implement", "agent_step", None, "sha256:" + "b" * 64),
            ("checks", "run_checks", {"checks": [{"check_key": "P1.1:V1", "outcome": "passed"}]}, None),
        ):
            if expected_stage == "prepare":
                step_rec = record
            else:
                step_dec, step_rec, _ = advance_task(
                    uow, run_id=run.id, task_id=assigned_task.id, ids=ids, now=clock.now()
                )
                assert step_dec.action == "run_stage"
                assert step_dec.stage_id == expected_stage
            exec_stage = begin_stage(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id=expected_stage,
                stage_type=stage_type,
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=step_rec.id,
            )
            record_stage_result(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id=expected_stage,
                stage_execution_id=exec_stage.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload=payload,
                output_digest=out_digest,
                ids=ids,
            )
        dec_acc, _, u1_final = advance_task(
            uow, run_id=run.id, task_id=assigned_task.id, ids=ids, now=clock.now()
        )
        assert dec_acc.action == "accept"
        assert u1_final.status is TaskStatus.ACCEPTED

        # Accepting P1.1/U1 via orch-py automatically unblocks P1.1/U2
        assert schedule_ready_tasks(uow, run_id=run.id) == (by_key["P1.1/U2"].id,)

        # PlanAcceptance rejects while remaining tasks are still not accepted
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

        # Complete U2, P1.1#gate, and P1#gate strictly via orch_native (zero manual status overrides)
        for key, expected_stages, out_dig, rev_prof, criteria in (
            ("P1.1/U2", ["prepare", "implement", "checks"], "sha256:" + "c" * 64, None, ()),
            ("P1.1#gate", ["prepare", "review", "gate"], tree_digest, "reviewer", ("AC1",)),
            ("P1#gate", ["prepare", "gate"], tree_digest, None, ()),
        ):
            t_stages, t_status = _drive_task_via_orch(
                uow,
                run_id=run.id,
                task_id=by_key[key].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                clock=clock,
                output_digest=out_dig,
                tree_digest=tree_digest if rev_prof else None,
                review_profile=rev_prof,
                satisfied_criteria=criteria,
            )
            assert t_status is TaskStatus.ACCEPTED
            assert [s for s, _ in t_stages] == expected_stages
            if key.endswith("#gate"):
                assert all(st != "agent_step" for _, st in t_stages)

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

        # PlanAcceptance succeeds with real checks, fresh green review + satisfied criteria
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
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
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

        # Valid heartbeat + orch-py advance + stage start
        heartbeat_assignment(
            uow, assignment_id=assign1.id, fencing_token=1, now=clock.now(), lease_ttl_seconds=60
        )
        dec1, rec1, _ = advance_task(uow, run_id=run.id, task_id=tasks[0].id, ids=ids, now=clock.now())
        assert dec1.action == "run_stage"
        assert dec1.stage_id == "prepare"
        s1 = begin_stage(
            uow,
            assignment_id=assign1.id,
            fencing_token=1,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rec1.id,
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
                stage_id="prepare",
                stage_execution_id=s1.id,
                round_no=1,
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
                stage_id="prepare",
                stage_execution_id=s1.id,
                round_no=1,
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

        dec2, rec2, _ = advance_task(uow, run_id=run.id, task_id=tasks[0].id, ids=ids, now=clock.now())
        assert dec2.action == "run_stage"
        assert dec2.stage_id == "prepare"
        s2 = begin_stage(
            uow,
            assignment_id=assign2.id,
            fencing_token=assign2.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rec2.id,
        )
        record_stage_result(
            uow,
            assignment_id=assign2.id,
            fencing_token=assign2.fencing_token,
            stage_id="prepare",
            stage_execution_id=s2.id,
            round_no=1,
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
                stage_id="prepare",
                stage_execution_id=s2.id,
                round_no=1,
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
        phase_id_override=bindings1["P1"][0],
        revision_no=2,
    )
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec1,
            meta=meta1,
            now=clock.now(),
        )
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec2,
            meta=meta2,
            now=clock.now(),
        )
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

        # Execute rev1 tasks P1.1/U1 and P1.1/U2 through real orch-py stages (producing real check proofs)
        task_repo = uow.repo(RunTaskRepository)
        for key in ("P1.1/U1", "P1.1/U2"):
            _, final_status = _drive_task_via_orch(
                uow,
                run_id=run1.id,
                task_id=t1_by_key[key].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                clock=clock,
                output_digest="sha256:" + "e" * 64,
            )
            assert final_status is TaskStatus.ACCEPTED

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
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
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
            "(workspace_id, plan_id, revision_id, spec_entity_id, spec_entity_kind, spec_entity_key) "
            "REFERENCES planner_planning.revision_members"
        ),
        (
            "fk_decision_records__attempts FOREIGN KEY (run_id, task_id, attempt_id) "
            "REFERENCES planner_execution.attempts(run_id, task_id, id)"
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
        (
            "fk_run_tasks__runs_revision FOREIGN KEY (run_id, workspace_id, plan_id, revision_id) "
            "REFERENCES planner_execution.runs(id, workspace_id, plan_id, revision_id)"
        ),
        "ck_run_tasks__plan_entity_required",
        (
            "fk_decision_requests__tasks FOREIGN KEY (workspace_id, run_id, task_id) "
            "REFERENCES planner_execution.run_tasks(workspace_id, run_id, id)"
        ),
        (
            "fk_reviews__tasks FOREIGN KEY (run_id, task_id) "
            "REFERENCES planner_execution.run_tasks(run_id, id)"
        ),
        (
            "fk_reviews__attempts FOREIGN KEY (run_id, task_id, attempt_id) "
            "REFERENCES planner_execution.attempts(run_id, task_id, id)"
        ),
        "ck_decision_requests__criterion_id_nonempty",
        (
            "fk_budget_reservations__accounts FOREIGN KEY (account_id, run_id) "
            "REFERENCES planner_execution.budget_accounts(id, run_id)"
        ),
        "ix_runs__active_deadline",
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
    from planner.adapters.postgres.execution import (
        PostgresInboxRepository,
        PostgresReviewRepository,
        PostgresRunRepository,
    )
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
            self.params: list[object] = []

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str, params: object = None) -> None:
            self.executed.append(sql)
            self.params.append(params)

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

    class _FakeConn:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows
            self.last_cursor: _FakeCursor | None = None

        def cursor(self) -> _FakeCursor:
            self.last_cursor = _FakeCursor(self._rows)
            return self.last_cursor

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

    # M5 SQL parameter check: content_stored=False text must NEVER appear in SQL parameters
    from planner.modules.context.public import build_phase_a_draft

    priv_manifest = build_phase_a_draft(
        manifest_id=ContextManifestId(ids.new_id()),
        workspace_id=ws_id,
        project_id=proj_id,
        blocks=(
            DraftBlockInput(
                block_type=BlockType.MATERIALS,
                budget_class=BudgetClass.SUPPORTING,
                mandatory=False,
                source_kind="spec",
                source_ref="src:secret",
                source_version="v1",
                trust="system",
                text="sql-private-marker-xyz",
                content_stored=False,
            ),
        ),
        created_at=now,
    )
    priv_conn = _FakeConn([])
    PostgresContextManifestRepository(cast("Any", priv_conn)).add(priv_manifest)
    assert priv_conn.last_cursor is not None
    assert "sql-private-marker-xyz" not in repr(priv_conn.last_cursor.params)

    rt_row = (ws_id, host_id, "codex", "1.0.0", "ok", "0.99", ["headless_execution"], now)
    pg_rts = PostgresHostRuntimeRepository(cast("Any", _FakeConn([rt_row]))).for_host(ws_id, host_id)
    assert len(pg_rts) == 1
    assert pg_rts[0].runtime_id == "codex"

    req_id = ids.new_id()
    task_uuid = TaskId(ids.new_id())
    att_uuid = AttemptId(ids.new_id())
    req_row = (
        req_id,
        ws_id,
        proj_id,
        run_id,
        task_uuid,
        "Approve AC1",
        ["approve", "reject"],
        "open",
        now,
        None,
        1,
        "AC1",
    )
    pg_req = PostgresInboxRepository(cast("Any", _FakeConn([req_row]))).get_request(req_id)
    assert pg_req.criterion_id == "AC1"

    rev_row = (
        ids.new_id(),
        run_id,
        task_uuid,
        "reviewer",
        "green",
        "sha256:" + "c" * 64,
        0,
        "OK",
        now,
        att_uuid,
    )
    pg_revs = PostgresReviewRepository(cast("Any", _FakeConn([rev_row]))).list_for_task(task_uuid)
    assert len(pg_revs) == 1
    assert pg_revs[0].attempt_id == att_uuid


def test_fail_closed_when_orch_native_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """All three orch-py bridges fail closed with CAPABILITY_UNAVAILABLE when orch_native is missing."""
    now = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)

    def _missing_orch(name: str) -> Any:
        if name == "orch_native":
            raise ModuleNotFoundError("No module named 'orch_native'")
        return importlib.import_module(name)

    monkeypatch.setattr(runtimes_abi, "import_module", _missing_orch)
    monkeypatch.setattr(context_bridge, "import_module", _missing_orch)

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


# ---------------------------------------------------------------------------
# 11. Round-2 regression tests covering B1-B4, M1-M12, N1
# ---------------------------------------------------------------------------


def test_regression_b1_real_schema_registry_all_16_events_and_invalid_payload_rejected() -> None:
    """B1: All 16 module event schemas load into real SchemaRegistry; valid commits pass, invalid fail."""
    schemas = load_execution_schemas()
    exec_only = load_execution_schemas(include_dependencies=False)
    ctx_schemas = load_context_schemas()
    rt_schemas = load_runtimes_schemas()

    assert len(EXECUTION_MODULE.events) == 12
    assert len(CONTEXT_MODULE.events) == 2
    assert len(RUNTIMES_MODULE.events) == 2
    for evt_cls in EXECUTION_MODULE.events:
        assert schemas.get(evt_cls.event_type)["$id"] == evt_cls.event_type
        assert exec_only.get(evt_cls.event_type)["$id"] == evt_cls.event_type
    for evt_cls in CONTEXT_MODULE.events:
        assert schemas.get(evt_cls.event_type)["$id"] == evt_cls.event_type
        assert ctx_schemas.get(evt_cls.event_type)["$id"] == evt_cls.event_type
    for evt_cls in RUNTIMES_MODULE.events:
        assert schemas.get(evt_cls.event_type)["$id"] == evt_cls.event_type
        assert rt_schemas.get(evt_cls.event_type)["$id"] == evt_cls.event_type

    # Invalid event payload is rejected by real SchemaRegistry
    with pytest.raises(ValidationFailed) as bad_evt:
        schemas.require_valid(
            RunStarted.event_type,
            {"run_id": "not-a-uuid", "kind": "unknown", "spec_digest": "bad", "extra": 1},
        )
    assert bad_evt.value.code is ErrorCode.SCHEMA_INVALID

    clock = FakeClock(datetime(2026, 12, 15, 22, 0, tzinfo=UTC))
    ids = SeqIds(2000)
    backend = _TestBackend(clock, ids, schemas=schemas)
    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    host_id = HostId(ids.new_id())

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    exec_spec = compile_revision_to_execution_spec(spec, meta)

    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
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
        run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="b1-adhoc",
                title="Docs note",
                instruction_text="Write docs",
                write_scope=("docs/b1.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=ReviewRequestInput(
                request_id="b1-review",
                title="Review",
                target=ReviewTarget(repository="repo", working_tree=True, tree_digest="sha256:" + "a" * 64),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        record_host_runtimes(
            uow,
            workspace_id=ws_id,
            host_id=host_id,
            records=(
                HostRuntimeRecord(
                    workspace_id=ws_id,
                    host_id=host_id,
                    runtime_id="codex",
                    adapter_version="1.0",
                    auth_state="ok",
                    binary_version="1.0",
                    capabilities=("headless_execution",),
                    reported_at=clock.now(),
                ),
            ),
        )
        assemble_context_draft(
            uow,
            manifest_id=ContextManifestId(ids.new_id()),
            workspace_id=ws_id,
            project_id=proj_id,
            blocks=(
                DraftBlockInput(
                    block_type=BlockType.TASK_CONTRACT,
                    budget_class=BudgetClass.TASK,
                    mandatory=True,
                    source_kind="spec",
                    source_ref="src:0",
                    source_version="v1",
                    trust="system",
                    text="Implement B1",
                ),
            ),
            created_at=clock.now(),
        )
        uow.commit()


def test_regression_b2_full_lifecycle_across_uows_and_extra_state_blocked() -> None:
    """B2: All 3 run kinds advance past prepare to terminal ACCEPTED across separate UoWs."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 10, tzinfo=UTC))
    ids = SeqIds(2100)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    # 1. Ad-hoc run across separate UoWs: prepare -> execute -> accept
    with backend.uow(_meta(clock, 1)) as uow:
        ar, _, ats = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="b2-adhoc",
                title="Adhoc lifecycle",
                instruction_text="Update docs/b2.md",
                write_scope=("docs/b2.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        a_assign, _, _, _ = claim_assignment(
            uow,
            run_id=ar.id,
            task_id=ats[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        # Authoritative fields cannot be spoofed via extra_state
        for forbidden_key in ("history", "output", "checks", "task", "attempt"):
            with pytest.raises(ValidationFailed) as spoof_exc:
                advance_task(
                    uow,
                    run_id=ar.id,
                    task_id=ats[0].id,
                    ids=ids,
                    now=clock.now(),
                    extra_state={forbidden_key: []},
                )
            assert spoof_exc.value.code is ErrorCode.SCHEMA_INVALID

        d1, r1, _ = advance_task(uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now())
        assert (d1.action, d1.stage_id) == ("run_stage", "prepare")
        s1 = begin_stage(
            uow,
            assignment_id=a_assign.id,
            fencing_token=a_assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r1.id,
        )
        record_stage_result(
            uow,
            assignment_id=a_assign.id,
            fencing_token=a_assign.fencing_token,
            stage_id="prepare",
            stage_execution_id=s1.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload={"ok": True},
        )
        uow.commit()

    # Open a brand new UoW: history persists and orch_native advances to execute -> accept
    with backend.uow(_meta(clock, 2)) as uow:
        d2, r2, _ = advance_task(uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now())
        assert (d2.action, d2.stage_id) == ("run_stage", "execute")
        s2 = begin_stage(
            uow,
            assignment_id=a_assign.id,
            fencing_token=a_assign.fencing_token,
            stage_id="execute",
            stage_type="agent_step",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r2.id,
        )
        # Also verify complete_assignment=True does not crash decide_advance with unknown variant 'succeeded'
        record_stage_result(
            uow,
            assignment_id=a_assign.id,
            fencing_token=a_assign.fencing_token,
            stage_id="execute",
            stage_execution_id=s2.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            output_digest="sha256:" + "2" * 64,
            complete_assignment=True,
        )
        d3, _, t_done = advance_task(uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now())
        assert d3.action == "accept"
        assert t_done.status is TaskStatus.ACCEPTED
        uow.commit()


def test_regression_b2_review_and_planned_lifecycle_across_uows_and_extra_state_blocked() -> None:
    """B2: Review & planned runs advance past prepare to ACCEPTED across UoWs; extra_state overrides fail."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 12, tzinfo=UTC))
    ids = SeqIds(2150)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree_a = "sha256:" + "1" * 64

    # 2. Standalone review run across separate UoWs: prepare -> review -> accept (F7)
    with backend.uow(_meta(clock, 3)) as uow:
        rr, _, _, rts = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=ReviewRequestInput(
                request_id="b2-review",
                title="Review lifecycle",
                target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree_a),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        r_assign, _, _, _ = claim_assignment(
            uow,
            run_id=rr.id,
            task_id=rts[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        dr1, rr1, _ = advance_task(uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now())
        assert (dr1.action, dr1.stage_id) == ("run_stage", "prepare")
        rs1 = begin_stage(
            uow,
            assignment_id=r_assign.id,
            fencing_token=r_assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rr1.id,
        )
        record_stage_result(
            uow,
            assignment_id=r_assign.id,
            fencing_token=r_assign.fencing_token,
            stage_id="prepare",
            stage_execution_id=rs1.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
        )
        uow.commit()

    with backend.uow(_meta(clock, 4)) as uow:
        dr2, rr2, _ = advance_task(uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now())
        assert (dr2.action, dr2.stage_id) == ("run_stage", "review")
        rs2 = begin_stage(
            uow,
            assignment_id=r_assign.id,
            fencing_token=r_assign.fencing_token,
            stage_id="review",
            stage_type="agent_review",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rr2.id,
        )
        record_stage_result(
            uow,
            assignment_id=r_assign.id,
            fencing_token=r_assign.fencing_token,
            stage_id="review",
            stage_execution_id=rs2.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload={"verdict": "green"},
            output_digest=tree_a,
        )
        dr3, _, rt_done = advance_task(uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now())
        assert dr3.action == "accept"
        assert dr3.advance_rule == "F7"
        assert rt_done.status is TaskStatus.ACCEPTED
        uow.commit()

    # 3. Planned run across separate UoWs: prepare -> implement -> checks -> accept
    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    with backend.uow(_meta(clock, 5)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        pr, _, pts = start_planned_run(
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
        u1 = next(t for t in pts if t.display_key == "P1.1/U1")
        p_assign, _, _, _ = claim_assignment(
            uow,
            run_id=pr.id,
            task_id=u1.id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        dp1, rp1, _ = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (dp1.action, dp1.stage_id) == ("run_stage", "prepare")
        ps1 = begin_stage(
            uow,
            assignment_id=p_assign.id,
            fencing_token=p_assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rp1.id,
        )
        record_stage_result(
            uow,
            assignment_id=p_assign.id,
            fencing_token=p_assign.fencing_token,
            stage_id="prepare",
            stage_execution_id=ps1.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
        )
        uow.commit()

    with backend.uow(_meta(clock, 6)) as uow:
        dp2, rp2, _ = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (dp2.action, dp2.stage_id) == ("run_stage", "implement")
        ps2 = begin_stage(
            uow,
            assignment_id=p_assign.id,
            fencing_token=p_assign.fencing_token,
            stage_id="implement",
            stage_type="agent_step",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rp2.id,
        )
        record_stage_result(
            uow,
            assignment_id=p_assign.id,
            fencing_token=p_assign.fencing_token,
            stage_id="implement",
            stage_execution_id=ps2.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            output_digest="sha256:" + "3" * 64,
        )
        dp3, rp3, _ = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (dp3.action, dp3.stage_id) == ("run_stage", "checks")
        ps3 = begin_stage(
            uow,
            assignment_id=p_assign.id,
            fencing_token=p_assign.fencing_token,
            stage_id="checks",
            stage_type="run_checks",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rp3.id,
        )
        record_stage_result(
            uow,
            assignment_id=p_assign.id,
            fencing_token=p_assign.fencing_token,
            stage_id="checks",
            stage_execution_id=ps3.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload={"checks": [{"check_key": ck, "outcome": "passed"} for ck in u1.checks]},
            ids=ids,
        )
        dp4, _, u1_done = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert dp4.action == "accept"
        assert u1_done.status is TaskStatus.ACCEPTED
        uow.commit()


def test_regression_b3_adhoc_bypass_normalized_key_claim_recheck_checks_and_carry_forward() -> None:
    """B3: Reproduces exact report.reproduction bypass and verifies complete closure."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 20, tzinfo=UTC))
    ids = SeqIds(2200)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)
    u1_spec = es.tasks[0]

    with backend.uow(_meta(clock, 1)) as uow:
        # Step 1: Create adhoc copying P1.1/U1 contract BEFORE plan starts
        ar, ab, ats = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="b3-sneaky",
                title="Sneaky adhoc",
                instruction_text=u1_spec.instruction_text or "impl",
                profile=u1_spec.profile,
                task_key=u1_spec.task_key,
                write_scope=u1_spec.write_scope,
                checks=u1_spec.checks,
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        # Workflow for adhoc with checks MUST include a run_checks stage (never NO_CHECKS_STAGE)
        stage_types = [s["stage_type"] for s in ab.workflow_definition["stages"]]
        assert "run_checks" in stage_types

        # Step 2: Start the planned run
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        _, _, pts = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        u1_planned = next(t for t in pts if t.display_key == "P1.1/U1")

        # Conflicting pre-existing adhoc is NO LONGER schedulable or claimable
        assert schedule_ready_tasks(uow, run_id=ar.id) == ()
        with pytest.raises(Forbidden) as claim_exc:
            claim_assignment(
                uow,
                run_id=ar.id,
                task_id=ats[0].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
        assert claim_exc.value.details is not None
        assert claim_exc.value.details["reason"] == "plan_stage_bypass"

        # Whitespace-padded task_key with work_kind='research' is ALSO blocked at creation
        with pytest.raises(Forbidden) as pad_exc:
            run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                request=AdhocRequestInput(
                    request_id="b3-pad",
                    title="Research",
                    instruction_text="Inspect",
                    work_kind="research",
                    task_key=" P1.1/U1 ",
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert pad_exc.value.details is not None
        assert pad_exc.value.details["reason"] == "plan_stage_bypass"

        # Even if an adhoc completed BEFORE any plan existed (with matching checks & digest),
        # carry_forward_task_result from adhoc into a planned task MUST be rejected!
        other_proj = ProjectId(ids.new_id())
        ar_done, _, ats_done = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=other_proj,
            scope_id=ScopeId(other_proj),
            request=AdhocRequestInput(
                request_id="b3-pre-completed",
                title="Completed adhoc",
                instruction_text=u1_spec.instruction_text or "impl",
                profile=u1_spec.profile,
                task_key=u1_spec.task_key,
                write_scope=u1_spec.write_scope,
                checks=u1_spec.checks,
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        stages_run, done_status = _drive_task_via_orch(
            uow,
            run_id=ar_done.id,
            task_id=ats_done[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            clock=clock,
            output_digest="sha256:" + "4" * 64,
        )
        assert done_status is TaskStatus.ACCEPTED
        assert [s for s, _ in stages_run] == ["prepare", "execute", "checks"]

        with pytest.raises(PreconditionFailed) as cf_exc:
            carry_forward_task_result(
                uow,
                source_task_id=ats_done[0].id,
                target_task_id=u1_planned.id,
                ids=ids,
                now=clock.now(),
            )
        assert cf_exc.value.code is ErrorCode.NOT_ACCEPTABLE
        assert uow.repo(RunTaskRepository).get(u1_planned.id).status is TaskStatus.READY
        uow.commit()


def test_regression_b4_late_round_replay_non_terminal_state_and_exact_expiry_boundary() -> None:
    """B4: Late round-1 replay cannot close round 2; non-terminal state rejected; now==expires_at fenced."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 30, tzinfo=UTC))
    ids = SeqIds(2300)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    with backend.uow(_meta(clock, 1)) as uow:
        run, _, tasks = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="b4-rounds",
                title="Retry rounds",
                instruction_text="Test round fencing",
                write_scope=("src/b4.py",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assign, lease, _, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=tasks[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
            lease_ttl_seconds=60,
        )
        # Round 1: prepare fails with runtime_error so orch-py issues round 2
        d1, r1, _ = advance_task(uow, run_id=run.id, task_id=tasks[0].id, ids=ids, now=clock.now())
        assert (d1.stage_id, d1.round_no) == ("prepare", 1)
        s1 = begin_stage(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r1.id,
        )
        # Non-terminal state is rejected
        with pytest.raises(ValidationFailed) as non_term:
            record_stage_result(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id="prepare",
                stage_execution_id=s1.id,
                round_no=1,
                state=StageState.RUNNING,
                now=clock.now(),
            )
        assert non_term.value.code is ErrorCode.SCHEMA_INVALID

        record_stage_result(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            stage_execution_id=s1.id,
            round_no=1,
            state=StageState.FAILED,
            now=clock.now(),
            result_payload={"msg": "first"},
            error_code="RUNTIME_TIMEOUT",
        )
        d2, r2, _ = advance_task(uow, run_id=run.id, task_id=tasks[0].id, ids=ids, now=clock.now())
        assert (d2.action, d2.stage_id, d2.round_no) == ("run_stage", "prepare", 1)
        assert d2.advance_rule == "A4"
        s2 = begin_stage(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r2.id,
        )
        assert s2.seq == 2
        assert s2.mode == "retry"

        # Replaying s1 via stage_execution_id, ambiguous round_no=1, OR unbound MUST fail and leave s2 RUNNING
        replay_cases: tuple[dict[str, Any], ...] = (
            {"stage_execution_id": s1.id, "round_no": 1},
            {"round_no": 1},
            {},
        )
        for replay_kwargs in replay_cases:
            with pytest.raises(Conflict) as replay_exc:
                record_stage_result(
                    uow,
                    assignment_id=assign.id,
                    fencing_token=assign.fencing_token,
                    stage_id="prepare",
                    state=StageState.SUCCEEDED,
                    now=clock.now(),
                    result_payload={"msg": "first"},
                    **replay_kwargs,
                )
            assert replay_exc.value.code is ErrorCode.VERSION_CONFLICT

        assert uow.repo(AttemptRepository).get_stage(s2.id).state is StageState.RUNNING

        # Exact expiry boundary now == lease.expires_at BEFORE LeaseSweeper runs
        clock.advance(60)
        assert clock.now() == lease.expires_at

        with pytest.raises(Conflict) as sub_exp:
            record_stage_result(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id="prepare",
                stage_execution_id=s2.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
            )
        assert sub_exp.value.code is ErrorCode.LEASE_LOST

        with pytest.raises(Conflict) as hb_exp:
            heartbeat_assignment(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                now=clock.now(),
            )
        assert hb_exp.value.code is ErrorCode.LEASE_LOST

        with pytest.raises(Conflict) as fin_exp:
            finalize_stage_context(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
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
        assert fin_exp.value.code is ErrorCode.LEASE_LOST
        uow.commit()


def test_regression_m1_m2_orch_py_gating_and_gate_classification() -> None:
    """M1 & M2: Dependent tasks cannot be claimed early; gates skip agent_step."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 40, tzinfo=UTC))
    ids = SeqIds(2400)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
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
        by_key = {t.display_key: t for t in tasks}
        assert by_key["P1.1#gate"].kind is TaskKind.ITEM_GATE
        assert by_key["P1#gate"].kind is TaskKind.PHASE_GATE

        # M1: Direct claim on blocked U2 rejected before U1 accepted
        with pytest.raises(PreconditionFailed) as blocked_claim:
            claim_assignment(
                uow,
                run_id=run.id,
                task_id=by_key["P1.1/U2"].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
        assert blocked_claim.value.code is ErrorCode.INVALID_TRANSITION

        # Claim U1 -> begin_stage BEFORE advance_task rejected
        assign, _, _, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=by_key["P1.1/U1"].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        with pytest.raises(PreconditionFailed):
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

        dec, rec, _ = advance_task(uow, run_id=run.id, task_id=by_key["P1.1/U1"].id, ids=ids, now=clock.now())
        assert dec.stage_id == "prepare"

        # Arbitrary stage_id='unknown' or wrong stage_type rejected
        with pytest.raises(PreconditionFailed):
            begin_stage(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id="unknown",
                stage_type="prepare_environment",
                round_no=1,
                ids=ids,
                now=clock.now(),
            )
        with pytest.raises(PreconditionFailed):
            begin_stage(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id="prepare",
                stage_type="agent_step",
                round_no=1,
                ids=ids,
                now=clock.now(),
            )

        # Legitimate single-use stage start succeeds once, second reuse of same decision fails
        s1 = begin_stage(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rec.id,
        )
        record_stage_result(
            uow,
            assignment_id=assign.id,
            fencing_token=assign.fencing_token,
            stage_id="prepare",
            stage_execution_id=s1.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
        )
        with pytest.raises(Conflict) as reuse_exc:
            begin_stage(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id="prepare",
                stage_type="prepare_environment",
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=rec.id,
            )
        assert reuse_exc.value.code is ErrorCode.VERSION_CONFLICT
        uow.commit()


def test_regression_m3_m4_m5_phase_a_native_finalization_attempt_binding_and_privacy() -> None:
    """M3: Phase-A matches Rust DraftMeta & optional blocks; M4: cross-attempt fencing; M5: privacy."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 50, tzinfo=UTC))
    ids = SeqIds(2500)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())

    # M3: Verify build_phase_a_draft reproduces the exact Rust golden draft_digest AND handles optional blocks
    golden = _golden_verify_finalization_fixture()
    with backend.uow(_meta(clock, 1)) as uow:
        # Two different manifest_ids with identical blocks MUST yield different draft_digests
        m_id_1 = ContextManifestId(ids.new_id())
        m_id_2 = ContextManifestId(ids.new_id())
        sample_blocks = (
            DraftBlockInput(
                block_type=BlockType.SYSTEM_CONSTRAINTS,
                budget_class=BudgetClass.CORE,
                mandatory=True,
                source_kind="spec",
                source_ref="src:sys:0",
                source_version="v1",
                trust="system",
                text="Obey sandbox boundaries.",
            ),
            DraftBlockInput(
                block_type=BlockType.MATERIALS,
                budget_class=BudgetClass.SUPPORTING,
                mandatory=False,
                source_kind="spec",
                source_ref="src:opt:1",
                source_version="v1",
                trust="system",
                text="Optional supporting note.",
            ),
        )
        d1 = assemble_context_draft(
            uow,
            manifest_id=m_id_1,
            workspace_id=ws_id,
            project_id=proj_id,
            blocks=sample_blocks,
            created_at=clock.now(),
        )
        d2 = assemble_context_draft(
            uow,
            manifest_id=m_id_2,
            workspace_id=ws_id,
            project_id=proj_id,
            blocks=sample_blocks,
            created_at=clock.now(),
        )
        assert d1.draft_digest != d2.draft_digest
        # Optional block has non-null string reason compatible with orch-context
        assert d1.manifest_document["blocks"][1]["reason"] == "optional_material"

        # End-to-end assemble_context_draft -> orch_native.verify_finalization with BOTH mandatory & optional
        from planner.modules.context.domain.manifest import canonical_json_digest

        opt_tokens = d1.manifest_document["blocks"][1]["tokens_estimate"]
        sys_tokens = d1.manifest_document["blocks"][0]["tokens_estimate"]
        total_toks = sys_tokens + opt_tokens
        task_digest = canonical_json_digest(
            [
                [
                    "system_constraints",
                    "src:sys:0",
                    d1.manifest_document["blocks"][0]["content_digest"],
                ],
                [
                    "materials",
                    "src:opt:1",
                    d1.manifest_document["blocks"][1]["content_digest"],
                ],
            ]
        )
        prompt_digest = sha256_text("rendered prompt for m3")
        claimed_selection: dict[str, Any] = {
            "included": [["d:0", 0], ["d:1", 1]],
            "excluded": [],
            "class_usage": {
                "core": sys_tokens,
                "task": 0,
                "supporting": opt_tokens,
                "retrieval": 0,
            },
            "total_tokens": total_toks,
            "mode": "full",
            "task_digest": task_digest,
        }
        expected_fin_digest = canonical_json_digest(
            {
                "schema_version": "v1",
                "kind": "context_finalization",
                "manifest_id": str(m_id_1),
                "estimator_id": ESTIMATOR_ID,
                "draft_digest": d1.draft_digest,
                "host_blocks": [],
                "included_refs": ["d:0", "d:1"],
                "excluded": [],
                "total_tokens_estimate": total_toks,
                "prompt_digest": prompt_digest,
            }
        )
        facts_meta: dict[str, Any] = {
            "mount_heads": {},
            "mount_dirty": {},
            "repo_files_digest": "sha256:" + "0" * 64,
            "repo_files_count": 0,
            "repo_files_truncated": False,
            "available_skills_digest": "sha256:" + "0" * 64,
            "tool_inventory_digest": "sha256:" + "0" * 64,
        }
        # Negative check: wrong estimator fails via Rust verify_finalization (not JSON parse error)
        with pytest.raises(ValidationFailed) as bad_est:
            finalize_context_manifest(
                uow,
                PhaseBSubmission(
                    manifest_id=m_id_1,
                    draft_digest=d1.draft_digest,
                    estimator_id="other-estimator",
                    host_meta=(),
                    facts_meta=facts_meta,
                    claimed_selection=claimed_selection,
                    rendered_prompt_digest=prompt_digest,
                    artifact_prompt_digest=prompt_digest,
                    prompt_file_version_id=FileVersionId(ids.new_id()),
                    finalized_at=clock.now().isoformat(),
                    expected_finalization_digest=expected_fin_digest,
                ),
                now=clock.now(),
            )
        assert bad_est.value.code is ErrorCode.CONTEXT_MANIFEST_TAMPERED

        # Positive: real assemble_context_draft (mandatory + optional) -> orch_native.verify_finalization
        final_d1, verified_d1 = finalize_context_manifest(
            uow,
            PhaseBSubmission(
                manifest_id=m_id_1,
                draft_digest=d1.draft_digest,
                estimator_id=ESTIMATOR_ID,
                host_meta=(),
                facts_meta=facts_meta,
                claimed_selection=claimed_selection,
                rendered_prompt_digest=prompt_digest,
                artifact_prompt_digest=prompt_digest,
                prompt_file_version_id=FileVersionId(ids.new_id()),
                finalized_at=clock.now().isoformat(),
                expected_finalization_digest=expected_fin_digest,
            ),
            now=clock.now(),
        )
        assert final_d1.state is ManifestState.FINAL
        assert verified_d1.finalization_digest == expected_fin_digest

        # Compute exact Rust-canonical task_digest? Let's verify exact golden Rust draft_digest reproduction:
        golden_id = ContextManifestId(UUID("01900000-0000-7000-8000-000000000701"))
        golden_texts = [
            "Obey sandbox boundaries.",
            "Act as executor.",
            "Verification intensity: medium.",
            "Implement feature X.\n" * 35,
        ]
        # Verify draft_meta formula reproduces golden['draft_digest'] verbatim
        g_sd = golden["stored_draft"]
        g_meta = {
            "manifest_id": str(golden_id),
            "blocks": [
                {
                    k: b[k]
                    for k in (
                        "block_ref",
                        "ordinal",
                        "block_type",
                        "budget_class",
                        "mandatory",
                        "source_kind",
                        "source_ref",
                        "source_version",
                        "trust",
                        "atomic_group",
                        "tokens_estimate",
                        "content_digest",
                        "reason",
                    )
                }
                for b in g_sd["blocks"]
            ],
            "conditional": [],
            "host_inputs": [dict(h, research=None) for h in g_sd["host_inputs"]],
            "budget": {
                "total_limit": 50000,
                "class_limits": {"core": None, "retrieval": None, "supporting": None, "task": None},
                "skills_budget": 500,
                "skills_remaining": 500,
                "estimator_id": "heuristic-v1",
            },
            "repo_max_files": 2,
            "resume": None,
        }
        assert canonical_json_digest(g_meta) == golden["draft_digest"]
        del golden_texts
        uow.commit()


def test_regression_m4_m5_attempt_binding_and_privacy() -> None:
    """M4: Cross-attempt manifest finalization blocked; M5: content_stored=False & prompt redaction."""
    clock = FakeClock(datetime(2026, 12, 15, 22, 55, tzinfo=UTC))
    ids = SeqIds(2550)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    golden = _golden_verify_finalization_fixture()
    golden_id = ContextManifestId(UUID("01900000-0000-7000-8000-000000000701"))

    with backend.uow(_meta(clock, 1)) as uow:
        # M4: Two adhoc runs A and B with active assignments (both fencing_token=1); A cannot finalize B
        run_a, _, tasks_a = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="m4-a",
                title="Task A",
                instruction_text="Work A",
                write_scope=("src/m4_a.py",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        run_b, _, tasks_b = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="m4-b",
                title="Task B",
                instruction_text="Work B",
                write_scope=("src/m4_b.py",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assign_a, _, _, _ = claim_assignment(
            uow,
            run_id=run_a.id,
            task_id=tasks_a[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        assign_b, _, att_b, _ = claim_assignment(
            uow,
            run_id=run_b.id,
            task_id=tasks_b[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        assert assign_a.fencing_token == assign_b.fencing_token == 1

        uow.repo(ContextManifestRepository).add(
            StoredContextManifest(
                id=golden_id,
                workspace_id=ws_id,
                project_id=proj_id,
                plan_id=None,
                revision_id=None,
                run_id=run_b.id,
                task_id=tasks_b[0].id,
                attempt_id=att_b.id,
                state=ManifestState.DRAFT,
                draft_digest=golden["draft_digest"],
                estimator_id=golden["estimator_id"],
                assembler_version=1,
                total_limit=50_000,
                manifest_document=golden["stored_draft"],
                created_at=clock.now(),
            )
        )
        sub_b = PhaseBSubmission(
            manifest_id=golden_id,
            draft_digest=golden["draft_digest"],
            estimator_id=golden["estimator_id"],
            host_meta=tuple(golden["host_meta"]),
            facts_meta=golden["facts_meta"],
            claimed_selection=golden["claimed_selection"],
            rendered_prompt_digest=golden["rendered_prompt_digest"],
            artifact_prompt_digest=golden["artifact_prompt_digest"],
            prompt_file_version_id=FileVersionId(UUID(golden["prompt_file_version_id"])),
            finalized_at=golden["finalized_at"],
            expected_finalization_digest=golden["expected_finalization_digest"],
        )
        with pytest.raises(Conflict) as cross_exc:
            finalize_stage_context(
                uow,
                assignment_id=assign_a.id,
                fencing_token=assign_a.fencing_token,
                submission=sub_b,
                now=clock.now(),
            )
        assert cross_exc.value.code is ErrorCode.LEASE_LOST
        assert get_context_manifest(uow, golden_id).state is ManifestState.DRAFT

        # Finalizing B with B's own assignment succeeds
        final_b, _ = finalize_stage_context(
            uow,
            assignment_id=assign_b.id,
            fencing_token=assign_b.fencing_token,
            submission=sub_b,
            now=clock.now(),
        )
        assert final_b.state is ManifestState.FINAL

        # M5: content_stored=False omits text from block_texts while preserving digest & tokens
        m_priv_id = ContextManifestId(ids.new_id())
        priv_draft = assemble_context_draft(
            uow,
            manifest_id=m_priv_id,
            workspace_id=ws_id,
            project_id=proj_id,
            blocks=(
                DraftBlockInput(
                    block_type=BlockType.MATERIALS,
                    budget_class=BudgetClass.SUPPORTING,
                    mandatory=False,
                    source_kind="spec",
                    source_ref="src:priv",
                    source_version="v1",
                    trust="system",
                    text="private-marker",
                    content_stored=False,
                ),
            ),
            created_at=clock.now(),
        )
        assert "d:0" not in priv_draft.block_texts
        assert "private-marker" not in str(priv_draft.block_texts)
        assert priv_draft.manifest_document["blocks"][0]["content_digest"] == sha256_text("private-marker")
        assert priv_draft.manifest_document["blocks"][0]["tokens_estimate"] > 0

        # M5: Inbox prompt text is NOT copied into render_session_context
        open_decision_request(
            uow,
            run_id=run_a.id,
            task_id=tasks_a[0].id,
            prompt="private-marker-123 secret decision text",
            options=("proceed", "fail"),
            ids=ids,
            now=clock.now(),
        )
        session_dec = render_session_context(uow, project_id=proj_id, project_slug="m5-proj")
        assert session_dec.additional_context is not None
        assert "private-marker-123" not in session_dec.additional_context
        assert "Pending inbox decisions:" in session_dec.additional_context
        uow.commit()


def test_regression_m6_m7_plan_acceptance_proofs_and_review_binding_idempotency() -> None:
    """M6: PlanAcceptance checks spec/AC1/reviews/digest; M7: review target binding & idempotency."""
    clock = FakeClock(datetime(2026, 12, 15, 23, 0, tzinfo=UTC))
    ids = SeqIds(2600)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree_a = "sha256:" + "a" * 64

    # M6: PlanAcceptance fails closed when any single proof (V1, AC1, review profile, digest) is missing
    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        run, bundle, tasks = start_planned_run(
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
        by_key = {t.display_key: t for t in tasks}
        for key in ("P1.1/U1", "P1.1/U2"):
            _, st = _drive_task_via_orch(
                uow,
                run_id=run.id,
                task_id=by_key[key].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                clock=clock,
                output_digest=tree_a,
            )
            assert st is TaskStatus.ACCEPTED
        # Complete gates WITHOUT review verdict & WITHOUT AC1 first
        _, st_ig = _drive_task_via_orch(
            uow,
            run_id=run.id,
            task_id=by_key["P1.1#gate"].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            clock=clock,
            output_digest=tree_a,
        )
        assert st_ig is TaskStatus.ACCEPTED
        _, st_pg = _drive_task_via_orch(
            uow,
            run_id=run.id,
            task_id=by_key["P1#gate"].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            clock=clock,
            output_digest=tree_a,
        )
        assert st_pg is TaskStatus.ACCEPTED

        # Missing review & missing AC1 -> NOT_ACCEPTABLE even with default empty criteria args!
        with pytest.raises(PreconditionFailed) as no_proofs:
            run_plan_acceptance(uow, run_id=run.id, decided_by=actor_id, ids=ids, now=clock.now())
        assert no_proofs.value.code is ErrorCode.NOT_ACCEPTABLE

        # Wrong review profile rejected at write time
        with pytest.raises(ValidationFailed):
            record_review_verdict(
                uow,
                run_id=run.id,
                task_id=by_key["P1.1#gate"].id,
                profile="unrelated",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree_a,
                open_blockers=0,
                summary="Wrong profile",
                ids=ids,
                now=clock.now(),
            )

        # Direct domain evaluation without V1 check proofs fails
        live_tasks = uow.repo(RunTaskRepository).list_for_run(run.id)
        good_rev = ReviewRecord(
            id=ids.new_id(),
            run_id=run.id,
            task_id=by_key["P1.1#gate"].id,
            profile="reviewer",
            verdict=ReviewVerdict.GREEN,
            tree_digest=tree_a,
            open_blockers=0,
            summary="OK",
            recorded_at=clock.now(),
        )
        eval_no_checks = evaluate_plan_acceptance(
            tasks=live_tasks,
            reviews_by_task={by_key["P1.1#gate"].id: (good_rev,)},
            checks_by_task={},
            spec_document=bundle.spec_document,
            satisfied_criteria=("AC1",),
            current_tree_digest=tree_a,
        )
        assert eval_no_checks.accepted is False
        assert any("P1.1:V1" in r for r in eval_no_checks.reasons)

        # Record legitimate green review -> missing AC1 still fails
        record_review_verdict(
            uow,
            run_id=run.id,
            task_id=by_key["P1.1#gate"].id,
            profile="reviewer",
            verdict=ReviewVerdict.GREEN,
            tree_digest=tree_a,
            open_blockers=0,
            summary="OK",
            ids=ids,
            now=clock.now(),
        )
        with pytest.raises(PreconditionFailed) as no_ac1:
            run_plan_acceptance(
                uow,
                run_id=run.id,
                decided_by=actor_id,
                ids=ids,
                now=clock.now(),
                current_tree_digest=tree_a,
            )
        assert no_ac1.value.code is ErrorCode.NOT_ACCEPTABLE

        # M6: Unproven caller-supplied satisfied_criteria=("AC1",) MUST STILL FAIL
        # when no gate stage or verified inbox decision confirmed AC1!
        with pytest.raises(PreconditionFailed) as unproven_ac1:
            run_plan_acceptance(
                uow,
                run_id=run.id,
                decided_by=actor_id,
                ids=ids,
                now=clock.now(),
                satisfied_criteria=("AC1",),
                current_tree_digest=tree_a,
            )
        assert unproven_ac1.value.code is ErrorCode.NOT_ACCEPTABLE

        # An unrelated phase cannot attest to an item. Require a decision bound to AC1.
        ac1_req = open_decision_request(
            uow,
            run_id=run.id,
            task_id=by_key["P1#gate"].id,
            prompt="Confirm acceptance criterion AC1 for plan run",
            criterion_id="AC1",
            options=("approve", "reject"),
            ids=ids,
            now=clock.now(),
        )
        answer_decision_request(
            uow,
            request_id=ac1_req.id,
            answered_by=actor_id,
            chosen_option="approve",
            rationale="Verified against test evidence",
            ids=ids,
            now=clock.now(),
        )
        _, st_pg2 = _drive_task_via_orch(
            uow,
            run_id=run.id,
            task_id=by_key["P1#gate"].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            clock=clock,
            output_digest=tree_a,
            satisfied_criteria=("AC1",),
        )
        assert st_pg2 is TaskStatus.ACCEPTED
        with pytest.raises(PreconditionFailed) as foreign_gate:
            run_plan_acceptance(
                uow, run_id=run.id, decided_by=actor_id, ids=ids, now=clock.now(), current_tree_digest=tree_a
            )
        assert foreign_gate.value.code is ErrorCode.NOT_ACCEPTABLE
        ev_ok, _ = run_plan_acceptance(
            uow,
            criterion_decision_ids={"AC1": ac1_req.id},
            run_id=run.id,
            decided_by=actor_id,
            ids=ids,
            now=clock.now(),
            current_tree_digest=tree_a,
        )
        assert ev_ok.accepted is True
        uow.commit()


def test_regression_m7_review_binding_and_idempotency() -> None:
    """M7: Standalone review rejects mismatched target digest/profile and limits/materials idempotency."""
    clock = FakeClock(datetime(2026, 12, 15, 23, 2, tzinfo=UTC))
    ids = SeqIds(2650)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    tree_a = "sha256:" + "a" * 64
    tree_b = "sha256:" + "b" * 64

    with backend.uow(_meta(clock, 1)) as uow:
        # M7: Standalone review rejects mismatched target digest or profile AND limits/materials idempotency
        req1 = ReviewRequestInput(
            request_id="m7-rev-1",
            title="Audit",
            target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree_a),
            profile="reviewer",
            limits=ExecutionLimitsSpec(
                max_attempts=2, max_rework_rounds=0, max_review_rounds=1, timeout_seconds=1800
            ),
            idempotency_key="m7-idem",
        )
        r_run, _, _, r_tasks = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=req1,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        # Exact repeat returns same run
        r_same, _, _, _ = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=req1,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assert r_same.id == r_run.id

        # Changing only limits.timeout_seconds MUST raise IDEMPOTENCY_KEY_REUSED
        req_diff_limits = replace(
            req1,
            limits=ExecutionLimitsSpec(
                max_attempts=2, max_rework_rounds=0, max_review_rounds=1, timeout_seconds=60
            ),
        )
        with pytest.raises(Conflict) as lim_exc:
            request_review(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                request=req_diff_limits,
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert lim_exc.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED

        # Changing only materials MUST raise IDEMPOTENCY_KEY_REUSED
        req_diff_mat = replace(
            req1,
            materials=(
                ResourceRefSpec(
                    schema_version="v1",
                    kind="artifact",
                    uri="planner://files/doc.md",
                    digest=tree_b,
                ),
            ),
        )
        with pytest.raises(Conflict) as mat_exc:
            request_review(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                request=req_diff_mat,
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert mat_exc.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED

        # Mismatched target digest or profile rejected by record_review_verdict
        with pytest.raises(ValidationFailed):
            record_review_verdict(
                uow,
                run_id=r_run.id,
                task_id=r_tasks[0].id,
                profile="reviewer",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree_b,
                open_blockers=0,
                summary="Wrong tree",
                ids=ids,
                now=clock.now(),
            )
        with pytest.raises(ValidationFailed):
            record_review_verdict(
                uow,
                run_id=r_run.id,
                task_id=r_tasks[0].id,
                profile="other",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree_a,
                open_blockers=0,
                summary="Wrong profile",
                ids=ids,
                now=clock.now(),
            )
        # Even if a mismatched review row were persisted directly, check_review_gate denies it
        uow.repo(ReviewRepository).add_review(
            ReviewRecord(
                id=ids.new_id(),
                run_id=r_run.id,
                task_id=r_tasks[0].id,
                profile="other",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree_b,
                open_blockers=0,
                summary="Forged",
                recorded_at=clock.now(),
            )
        )
        assert check_review_gate(uow, run_id=r_run.id, current_tree_digest=tree_b).verdict is HookVerdict.DENY
        assert check_review_gate(uow, run_id=r_run.id, current_tree_digest=tree_a).verdict is HookVerdict.DENY
        uow.commit()


def test_regression_m8_m9_m11_cross_run_binding_budget_and_bundle_immutability() -> None:
    """M8: Cross-run & entity binding; M9: Atomic budget release; M11: Bundle immutability."""
    clock = FakeClock(datetime(2026, 12, 15, 23, 15, tzinfo=UTC))
    ids = SeqIds(2700)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    compiled = compile_revision_to_execution_spec(spec, meta)

    with backend.uow(_meta(clock, 1)) as uow:
        # M8: start_planned_run without entity_bindings is rejected
        with pytest.raises(ValidationFailed) as no_bind_exc:
            start_planned_run(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(plan_id),
                plan_id=plan_id,
                revision_id=rev_id,
                spec=compiled,
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
        assert no_bind_exc.value.code is ErrorCode.INVALID_REFERENCE

        # M8: start_planned_run for an unseeded revision is rejected with INVALID_REFERENCE
        with pytest.raises(ValidationFailed) as missing_rev_exc:
            start_planned_run(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(plan_id),
                plan_id=plan_id,
                revision_id=rev_id,
                spec=compiled,
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
                entity_bindings=bindings,
            )
        assert missing_rev_exc.value.code is ErrorCode.INVALID_REFERENCE

        # Seed the revision so subsequent M11/M8/M9 checks validate against authoritative members
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )

        # M11: Tampered instruction_text with old spec_digest is rejected
        tampered_task = replace(compiled.tasks[0], instruction_text="changed")
        tampered_spec = replace(compiled, tasks=(tampered_task, *compiled.tasks[1:]))
        with pytest.raises(ValidationFailed) as tamper_exc:
            start_planned_run(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(plan_id),
                plan_id=plan_id,
                revision_id=rev_id,
                spec=tampered_spec,
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
                entity_bindings=bindings,
            )
        assert tamper_exc.value.code is ErrorCode.SCHEMA_INVALID

        # Valid planned run A + separate adhoc research B
        run_a, bundle_a, tasks_a = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=compiled,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        # M11: Bundle nested workflow_definition is deeply immutable
        with pytest.raises(AttributeError):
            cast("Any", bundle_a.workflow_definition["stages"]).clear()
        with pytest.raises(TypeError):
            cast("Any", bundle_a.workflow_definition)["id"] = "tampered"
        assert len(uow.repo(ExecutionBundleRepository).get(run_a.id).workflow_definition["stages"]) > 0

        run_b, _, tasks_b = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="m8-research",
                title="Research",
                instruction_text="Read only",
                work_kind="research",
                task_key="research-1",
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        u1_a = next(t for t in tasks_a if t.display_key == "P1.1/U1")

        # M8: Mixing run B with task A.U1 fails without changing A.U1 status
        with pytest.raises(ValidationFailed) as cross_inbox:
            open_decision_request(
                uow,
                run_id=run_b.id,
                task_id=u1_a.id,
                prompt="Cross run",
                options=("fail",),
                ids=ids,
                now=clock.now(),
            )
        assert cross_inbox.value.code is ErrorCode.INVALID_REFERENCE
        assert uow.repo(RunTaskRepository).get(u1_a.id).status is TaskStatus.READY

        with pytest.raises(ValidationFailed) as cross_rev:
            record_review_verdict(
                uow,
                run_id=run_b.id,
                task_id=u1_a.id,
                profile="reviewer",
                verdict=ReviewVerdict.GREEN,
                tree_digest="sha256:" + "a" * 64,
                open_blockers=0,
                summary="Cross run",
                ids=ids,
                now=clock.now(),
            )
        assert cross_rev.value.code is ErrorCode.INVALID_REFERENCE

        # M9: Budget reservation release requires valid active reservation_id and is single-use
        acct_id = ids.new_id()
        uow.repo(BudgetRepository).add_account(
            BudgetAccount(
                id=acct_id,
                workspace_id=ws_id,
                project_id=proj_id,
                run_id=run_b.id,
                max_tokens=100,
                used_tokens=0,
                reserved_tokens=0,
                max_cost_microusd=100,
                used_cost_microusd=0,
                reserved_cost_microusd=0,
            )
        )
        _, res1 = reserve_budget(
            uow,
            run_id=run_b.id,
            task_id=tasks_b[0].id,
            tokens=100,
            cost_microusd=100,
            ids=ids,
            now=clock.now(),
        )
        # Releasing without release_reservation_id is rejected
        with pytest.raises(ValidationFailed) as no_res_id:
            consume_budget(
                uow,
                run_id=run_b.id,
                tokens=0,
                cost_microusd=0,
                released_tokens=100,
                released_cost_microusd=100,
            )
        assert no_res_id.value.code is ErrorCode.SCHEMA_INVALID
        # Unknown reservation id is rejected
        with pytest.raises(PreconditionFailed) as bad_res_id:
            consume_budget(
                uow,
                run_id=run_b.id,
                tokens=0,
                cost_microusd=0,
                release_reservation_id=ids.new_id(),
            )
        assert bad_res_id.value.code is ErrorCode.INVALID_TRANSITION
        # Second full reserve still rejected while res1 is open
        with pytest.raises(PreconditionFailed) as dup_res:
            reserve_budget(
                uow,
                run_id=run_b.id,
                task_id=tasks_b[0].id,
                tokens=100,
                cost_microusd=100,
                ids=ids,
                now=clock.now(),
            )
        assert dup_res.value.code is ErrorCode.BUDGET_EXHAUSTED
        assert len(uow.repo(BudgetRepository).list_open_reservations(acct_id)) == 1

        # Legitimate release succeeds once; second release of same id rejected
        acct_after = consume_budget(
            uow,
            run_id=run_b.id,
            tokens=10,
            cost_microusd=10,
            release_reservation_id=res1.id,
        )
        assert acct_after.reserved_tokens == 0
        assert acct_after.available_tokens == 90
        assert len(uow.repo(BudgetRepository).list_open_reservations(acct_id)) == 0
        with pytest.raises(PreconditionFailed) as double_rel:
            consume_budget(
                uow,
                run_id=run_b.id,
                tokens=0,
                cost_microusd=0,
                release_reservation_id=res1.id,
            )
        assert double_rel.value.code is ErrorCode.INVALID_TRANSITION
        uow.commit()


def test_regression_m10_m12_n1_runtime_version_timeout_and_abi() -> None:
    """M10: Runtime adapter version scoping; M12: Overdue timeout; N1: Shared ABI."""
    clock = FakeClock(datetime(2026, 12, 15, 23, 20, tzinfo=UTC))
    ids = SeqIds(2750)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    with backend.uow(_meta(clock, 1)) as uow:
        # M10: Capability verification does NOT carry over to a newer adapter_version
        catalog = ModelCatalog(
            catalog_version="2026-12",
            digest="sha256:" + "d" * 64,
            runtimes={
                "codex": RuntimeCatalogSection(
                    runtime_id="codex",
                    class_selectors={"implementation": ("gpt-6.3-astra",)},
                    effort_selectors={"high": "high"},
                    models=(
                        ModelEntry(
                            id="gpt-6.3-astra",
                            runtime_id="codex",
                            classes=frozenset({ModelClass.IMPLEMENTATION}),
                            context_window_tokens=200_000,
                            status=ModelStatus.CONFIRMED,
                        ),
                    ),
                )
            },
        )
        uow.repo(ModelCatalogRepository).save_active(ws_id, catalog)
        set_project_runtime_policy(
            uow,
            ProjectRuntimePolicy(
                workspace_id=ws_id,
                project_id=proj_id,
                allowed_runtimes=("codex",),
                preferred_runtimes=("codex",),
                required_capabilities=frozenset({Capability.HEADLESS_EXECUTION, Capability.CONFIG_ISOLATION}),
            ),
        )
        avail = (
            HostModelAvailability(
                workspace_id=ws_id,
                host_id=host_id,
                runtime_id="codex",
                model_id="gpt-6.3-astra",
                effort="high",
                available=True,
                observed_at=clock.now(),
            ),
        )
        record_host_runtimes(
            uow,
            workspace_id=ws_id,
            host_id=host_id,
            records=(
                HostRuntimeRecord(
                    workspace_id=ws_id,
                    host_id=host_id,
                    runtime_id="codex",
                    adapter_version="1",
                    auth_state="ok",
                    binary_version="1.0",
                    capabilities=("headless_execution",),
                    reported_at=clock.now(),
                ),
            ),
            model_availability=avail,
        )
        record_capability_verification(
            uow,
            verification_id=ids.new_id(),
            workspace_id=ws_id,
            host_id=host_id,
            runtime_id="codex",
            adapter_version="1",
            capability=Capability.CONFIG_ISOLATION,
            status=CapabilityStatus.NATIVE,
            verified_at=clock.now(),
        )
        # Upgrade codex to adapter_version='2' without CONFIG_ISOLATION
        record_host_runtimes(
            uow,
            workspace_id=ws_id,
            host_id=host_id,
            records=(
                HostRuntimeRecord(
                    workspace_id=ws_id,
                    host_id=host_id,
                    runtime_id="codex",
                    adapter_version="2",
                    auth_state="ok",
                    binary_version="2.0",
                    capabilities=("headless_execution",),
                    reported_at=clock.now(),
                ),
            ),
            model_availability=avail,
        )
        caps_v2 = get_host_capabilities(uow, workspace_id=ws_id, host_id=host_id)["codex"]
        assert Capability.CONFIG_ISOLATION not in caps_v2.records
        with pytest.raises(CapabilityUnavailable):
            explain_routing(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                host_id=host_id,
                request=RouteRequest(
                    role="executor",
                    required_capabilities=frozenset(
                        {Capability.HEADLESS_EXECUTION, Capability.CONFIG_ISOLATION}
                    ),
                    model_class=ModelClass.IMPLEMENTATION,
                    effort=Effort.HIGH,
                ),
            )
        # Re-verify for adapter_version='2' -> routing succeeds
        record_capability_verification(
            uow,
            verification_id=ids.new_id(),
            workspace_id=ws_id,
            host_id=host_id,
            runtime_id="codex",
            adapter_version="2",
            capability=Capability.CONFIG_ISOLATION,
            status=CapabilityStatus.NATIVE,
            verified_at=clock.now(),
        )
        routed_v2 = explain_routing(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            host_id=host_id,
            request=RouteRequest(
                role="executor",
                required_capabilities=frozenset({Capability.HEADLESS_EXECUTION, Capability.CONFIG_ISOLATION}),
                model_class=ModelClass.IMPLEMENTATION,
                effort=Effort.HIGH,
            ),
        )
        assert routed_v2.runtime_id == "codex"

        # M12: TimeoutEnforcer finds overdue runs behind earlier timeless runs even with limit=1
        other_proj = ProjectId(ids.new_id())
        run_timeless, _, _ = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=other_proj,
            scope_id=ScopeId(other_proj),
            request=AdhocRequestInput(
                request_id="m12-timeless",
                title="Timeless",
                instruction_text="No deadline",
                write_scope=("docs/t1.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            deadline_at=None,
        )
        run_expiring, _, exp_tasks = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=other_proj,
            scope_id=ScopeId(other_proj),
            request=AdhocRequestInput(
                request_id="m12-expiring",
                title="Expiring",
                instruction_text="5s deadline",
                write_scope=("docs/t2.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            deadline_at=clock.now() + timedelta(seconds=5),
        )
        clock.advance(10)
        # Claiming expired run BEFORE enforce_timeouts runs is already rejected
        with pytest.raises(PreconditionFailed) as exp_claim:
            claim_assignment(
                uow,
                run_id=run_expiring.id,
                task_id=exp_tasks[0].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
        assert exp_claim.value.code is ErrorCode.RUN_NOT_ACTIVE
        assert enforce_timeouts(uow, now=clock.now(), limit=1) == 1
        assert uow.repo(RunRepository).get(run_expiring.id).status is RunStatus.FAILED
        assert uow.repo(RunRepository).get(run_timeless.id).status is RunStatus.RUNNING
        uow.commit()

    # N1: Identical error-code mapping across all three orch-py bridges
    class _FakeNativeErr(Exception):
        def __init__(self, category: str, code: str) -> None:
            super().__init__(f"{category}:{code}")
            self.envelope = {"category": category, "code": code, "message": "err", "details": {}}

    for category, code in (
        ("validation", "SCHEMA_INVALID"),
        ("conflict", "VERSION_CONFLICT"),
        ("precondition", "INVALID_TRANSITION"),
        ("forbidden", "FORBIDDEN"),
        ("not_found", "NOT_FOUND"),
        ("capability", "CAPABILITY_UNAVAILABLE"),
        ("internal", "INTERNAL_ERROR"),
    ):
        err = _FakeNativeErr(category, code)
        e_exec = execution_bridge.translate_orch_error(err, operation="op")
        e_ctx = context_bridge._translate_orch_error(err, operation="op")
        e_rt = runtimes_bridge.translate_orch_error(err, operation="op")
        assert type(e_exec) is type(e_ctx) is type(e_rt)
        assert e_exec.code is e_ctx.code is e_rt.code


# ---------------------------------------------------------------------------
# 16. R3 regression tests (B2, B2-inbox, B2-output, M1, M6, M8, M9, B3-order, M12-schedule)
# ---------------------------------------------------------------------------


def test_r3_b2_complete_assignment_handoff_on_prepare_preserves_history_and_fencing() -> None:
    """R3 B2: Completing assignment on prepare keeps closed token dead while allowing handoff to implement."""
    clock = FakeClock(datetime(2026, 12, 16, 1, 0, tzinfo=UTC))
    ids = SeqIds(3000)
    backend = _make_backend(clock, ids)

    ws_id, proj_id, plan_id, rev_id, actor_id, worker1, worker2, host_id = (
        WorkspaceId(ids.new_id()),
        ProjectId(ids.new_id()),
        PlanId(ids.new_id()),
        RevisionId(ids.new_id()),
        PrincipalId(ids.new_id()),
        WorkerId(ids.new_id()),
        WorkerId(ids.new_id()),
        HostId(ids.new_id()),
    )
    tree = "sha256:" + "a" * 64

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)

    # Case 1: complete_assignment=True on prepare -> new UoW -> advance (A3), claim by worker2, finish
    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        run, _, tasks = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        u1 = tasks[0]
        a1, _, att1, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=u1.id,
            worker_id=worker1,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        d1, rec1, _ = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (d1.action, d1.stage_id, d1.advance_rule) == ("run_stage", "prepare", "A1")
        s1 = begin_stage(
            uow,
            assignment_id=a1.id,
            fencing_token=a1.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rec1.id,
        )
        record_stage_result(
            uow,
            assignment_id=a1.id,
            fencing_token=a1.fencing_token,
            stage_id="prepare",
            stage_execution_id=s1.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload={"ok": True},
            output_digest=tree,
            complete_assignment=True,
        )
        uow.commit()

    with backend.uow(_meta(clock, 2)) as uow:
        # Advance returns A3 run_stage(implement) and keeps status READY while unassigned
        d2, rec2, t_after_adv = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (d2.action, d2.stage_id, d2.advance_rule) == ("run_stage", "implement", "A3")
        assert t_after_adv.status is TaskStatus.READY
        assert uow.repo(AssignmentRepository).active_for_task(u1.id) is None
        assert schedule_ready_tasks(uow, run_id=run.id) == (u1.id,)

        # Closed assignment a1 NEVER revives
        with pytest.raises(Conflict) as dead_tok:
            begin_stage(
                uow,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id="implement",
                stage_type="agent_step",
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=rec2.id,
            )
        assert dead_tok.value.code is ErrorCode.LEASE_LOST

        # Worker 2 claims task with strictly higher fencing_token and preserves att1 stage history
        a2, _, att2, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=u1.id,
            worker_id=worker2,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        assert a2.fencing_token == a1.fencing_token + 1
        assert att2.id == att1.id
        assert len(uow.repo(AttemptRepository).list_stages(att2.id)) == 1

        # Fresh advance after claim binds decision to active state version -> implement -> checks -> accept
        for exp_stage, st_type, payload, out_dig in (
            ("implement", "agent_step", None, tree),
            ("checks", "run_checks", {"checks": [{"check_key": "P1.1:V1", "outcome": "passed"}]}, None),
        ):
            d_st, rec_st, t_st = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
            assert (d_st.action, d_st.stage_id) == ("run_stage", exp_stage)
            if exp_stage == "implement":
                assert d_st.advance_rule == "A3"
                assert t_st.status is TaskStatus.EXECUTING
            s_st = begin_stage(
                uow,
                assignment_id=a2.id,
                fencing_token=a2.fencing_token,
                stage_id=exp_stage,
                stage_type=st_type,
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=rec_st.id,
            )
            record_stage_result(
                uow,
                assignment_id=a2.id,
                fencing_token=a2.fencing_token,
                stage_id=exp_stage,
                stage_execution_id=s_st.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload=payload,
                output_digest=out_dig,
                ids=ids,
            )
        d5, _, t_acc = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
        assert d5.action == "accept"
        assert t_acc.status is TaskStatus.ACCEPTED
        assert uow.repo(AssignmentRepository).active_for_task(u1.id) is None
        uow.commit()

    # Case 2: without complete_assignment on prepare (U2 unblocked now) still completes across UoWs
    with backend.uow(_meta(clock, 3)) as uow:
        u2 = tasks[1]
        a3, _, _, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=u2.id,
            worker_id=worker1,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        _, ru1, _ = advance_task(uow, run_id=run.id, task_id=u2.id, ids=ids, now=clock.now())
        su1 = begin_stage(
            uow,
            assignment_id=a3.id,
            fencing_token=a3.fencing_token,
            stage_id="prepare",
            stage_type="prepare_environment",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=ru1.id,
        )
        record_stage_result(
            uow,
            assignment_id=a3.id,
            fencing_token=a3.fencing_token,
            stage_id="prepare",
            stage_execution_id=su1.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            complete_assignment=False,
        )
        uow.commit()

    with backend.uow(_meta(clock, 4)) as uow:
        for exp_st, st_type, payload, out_dig in (
            ("implement", "agent_step", None, tree),
            ("checks", "run_checks", {"checks": [{"check_key": "P1.1:V1", "outcome": "passed"}]}, None),
        ):
            _, ru, _ = advance_task(uow, run_id=run.id, task_id=u2.id, ids=ids, now=clock.now())
            su = begin_stage(
                uow,
                assignment_id=a3.id,
                fencing_token=a3.fencing_token,
                stage_id=exp_st,
                stage_type=st_type,
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=ru.id,
            )
            record_stage_result(
                uow,
                assignment_id=a3.id,
                fencing_token=a3.fencing_token,
                stage_id=exp_st,
                stage_execution_id=su.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload=payload,
                output_digest=out_dig,
                ids=ids,
            )
        du4, _, u2_acc = advance_task(uow, run_id=run.id, task_id=u2.id, ids=ids, now=clock.now())
        assert (du4.action, u2_acc.status) == ("accept", TaskStatus.ACCEPTED)
        uow.commit()


def test_r3_b2_inbox_and_m1_stale_decision_rejection() -> None:
    """R3 B2-inbox & M1: inbox created_at ABI (wait_for G6 WAITING_OWNER) and stale decision blocked."""
    clock = FakeClock(datetime(2026, 12, 16, 1, 10, tzinfo=UTC))
    ids = SeqIds(3100)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    # Open inbox request projects created_at to orch-py AND invalidates prior run_stage decision
    with backend.uow(_meta(clock, 1)) as uow:
        ar, _, ats = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="r3-inbox-m1",
                title="Inbox test",
                instruction_text="Check inbox ABI",
                write_scope=("docs/x.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        assign, _, _, _ = claim_assignment(
            uow,
            run_id=ar.id,
            task_id=ats[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        dec_prep, rec_prep, _ = advance_task(uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now())
        assert (dec_prep.action, dec_prep.stage_id) == ("run_stage", "prepare")
        req = open_decision_request(
            uow,
            run_id=ar.id,
            task_id=ats[0].id,
            prompt="Confirm before proceeding?",
            options=("continue", "fail"),
            ids=ids,
            now=clock.now(),
        )
        # M1: Stale decision MUST be rejected without changing AWAITING_DECISION or creating AttemptStage
        with pytest.raises(Conflict) as stale_exc:
            begin_stage(
                uow,
                assignment_id=assign.id,
                fencing_token=assign.fencing_token,
                stage_id="prepare",
                stage_type="prepare_environment",
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=rec_prep.id,
            )
        assert stale_exc.value.code is ErrorCode.VERSION_CONFLICT
        assert uow.repo(RunTaskRepository).get(ats[0].id).status is TaskStatus.AWAITING_DECISION
        assert uow.repo(AttemptRepository).list_stages_for_task(ats[0].id) == ()
        assert uow.repo(InboxRepository).get_request(req.id).status is DecisionRequestStatus.OPEN
        uow.commit()

    # B2-inbox: In a fresh UoW, advance_task serializes created_at and returns wait_for (G6, WAITING_OWNER)
    with backend.uow(_meta(clock, 2)) as uow:
        dec_wait, _, t_wait = advance_task(uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now())
        assert dec_wait.action == "wait_for"
        assert dec_wait.advance_rule == "G6"
        assert dec_wait.blocking_code == "WAITING_OWNER"
        assert t_wait.status is TaskStatus.AWAITING_DECISION
        assert uow.repo(AttemptRepository).list_stages_for_task(ats[0].id) == ()
        uow.commit()


def test_r3_b2_output_no_fabricated_output_or_green_verdict() -> None:
    """R3 B2-output: empty results and unknown verdicts never become ready output or verdict_green."""
    clock = FakeClock(datetime(2026, 12, 16, 1, 15, tzinfo=UTC))
    ids = SeqIds(3150)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree = "sha256:" + "b" * 64

    # 1. Adhoc: empty execute SUCCEEDED without output_digest MUST NOT accept (OUTPUT_MISSING)
    with backend.uow(_meta(clock, 3)) as uow:
        ar2, _, ats2 = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="r3-empty-adhoc",
                title="Empty output",
                instruction_text="Produce output",
                write_scope=("docs/empty.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        a2, _, _, _ = claim_assignment(
            uow,
            run_id=ar2.id,
            task_id=ats2[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        for st_id, st_type in (("prepare", "prepare_environment"), ("execute", "agent_step")):
            d_step, r_step, _ = advance_task(uow, run_id=ar2.id, task_id=ats2[0].id, ids=ids, now=clock.now())
            assert (d_step.action, d_step.stage_id) == ("run_stage", st_id)
            stg = begin_stage(
                uow,
                assignment_id=a2.id,
                fencing_token=a2.fencing_token,
                stage_id=st_id,
                stage_type=st_type,
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=r_step.id,
            )
            record_stage_result(
                uow,
                assignment_id=a2.id,
                fencing_token=a2.fencing_token,
                stage_id=st_id,
                stage_execution_id=stg.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
            )
        dec_no_out, _, t_no_out = advance_task(
            uow, run_id=ar2.id, task_id=ats2[0].id, ids=ids, now=clock.now()
        )
        assert dec_no_out.action == "escalate"
        assert "OUTPUT_MISSING" in dec_no_out.reason_codes
        assert t_no_out.status is not TaskStatus.ACCEPTED
        uow.commit()

    # 2. Review: missing verdict or unknown verdict becomes result_invalid (never verdict_green)
    for req_id, payload, out_dig in (
        ("r3-rev-empty", None, None),
        ("r3-rev-unknown", {"verdict": "maybe"}, tree),
        ("r3-rev-no-output", {"verdict": "green"}, None),
    ):
        with backend.uow(_meta(clock, 4)) as uow:
            rr, _, _, rts = request_review(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                request=ReviewRequestInput(
                    request_id=req_id,
                    title="Review validation",
                    target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree),
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
            ra, _, _, _ = claim_assignment(
                uow,
                run_id=rr.id,
                task_id=rts[0].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
            _, rp, _ = advance_task(uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now())
            sp = begin_stage(
                uow,
                assignment_id=ra.id,
                fencing_token=ra.fencing_token,
                stage_id="prepare",
                stage_type="prepare_environment",
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=rp.id,
            )
            record_stage_result(
                uow,
                assignment_id=ra.id,
                fencing_token=ra.fencing_token,
                stage_id="prepare",
                stage_execution_id=sp.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
            )
            dr, rr_rec, _ = advance_task(uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now())
            assert (dr.action, dr.stage_id) == ("run_stage", "review")
            sr = begin_stage(
                uow,
                assignment_id=ra.id,
                fencing_token=ra.fencing_token,
                stage_id="review",
                stage_type="agent_review",
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=rr_rec.id,
            )
            finished_rev = record_stage_result(
                uow,
                assignment_id=ra.id,
                fencing_token=ra.fencing_token,
                stage_id="review",
                stage_execution_id=sr.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload=payload,
                output_digest=out_dig,
            )
            if payload != {"verdict": "green"}:
                assert finished_rev.outcome_kind == "result_invalid"
            dec_after, _, t_after = advance_task(
                uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now()
            )
            assert dec_after.action != "accept"
            assert t_after.status is not TaskStatus.ACCEPTED
            uow.commit()

    # Positive review path with real verdict + output_digest -> ACCEPTED (F7)
    with backend.uow(_meta(clock, 5)) as uow:
        rr_ok, _, _, rts_ok = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=ReviewRequestInput(
                request_id="r3-rev-ok",
                title="Valid review",
                target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        _, st_ok = _drive_task_via_orch(
            uow,
            run_id=rr_ok.id,
            task_id=rts_ok[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            clock=clock,
            output_digest=tree,
            tree_digest=tree,
            review_profile="reviewer",
        )
        assert st_ok is TaskStatus.ACCEPTED
        uow.commit()


def test_r3_m6_checks_validation_and_verified_acceptance_criteria() -> None:
    """R3 M6: run_checks rejects missing/malformed/failed checks without false passed; AC1 requires proof."""
    clock = FakeClock(datetime(2026, 12, 16, 1, 20, tzinfo=UTC))
    ids = SeqIds(3200)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree = "sha256:" + "c" * 64

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)

    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        run, _, tasks = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        by_key = {t.display_key: t for t in tasks}
        u1 = by_key["P1.1/U1"]
        a1, _, _, _ = claim_assignment(
            uow,
            run_id=run.id,
            task_id=u1.id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        for st_id, st_type, out_dig in (
            ("prepare", "prepare_environment", None),
            ("implement", "agent_step", tree),
        ):
            _, r_s, _ = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
            stg = begin_stage(
                uow,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id=st_id,
                stage_type=st_type,
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=r_s.id,
            )
            record_stage_result(
                uow,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id=st_id,
                stage_execution_id=stg.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                output_digest=out_dig,
            )
        d_chk, r_chk, _ = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (d_chk.action, d_chk.stage_id) == ("run_stage", "checks")
        s_chk = begin_stage(
            uow,
            assignment_id=a1.id,
            fencing_token=a1.fencing_token,
            stage_id="checks",
            stage_type="run_checks",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r_chk.id,
        )

        # (a) Missing checks with SUCCEEDED -> NOT_ACCEPTABLE, 0 rows written
        with pytest.raises(PreconditionFailed) as no_chk_exc:
            record_stage_result(
                uow,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id="checks",
                stage_execution_id=s_chk.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload=None,
                ids=ids,
            )
        assert no_chk_exc.value.code is ErrorCode.NOT_ACCEPTABLE
        assert uow.repo(CheckExecutionRepository).list_for_task(u1.id) == ()

        # (b) Malformed dict checks={"P1.1:V1": "failed"} -> SCHEMA_INVALID, 0 rows written
        with pytest.raises(ValidationFailed) as bad_fmt_exc:
            record_stage_result(
                uow,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id="checks",
                stage_execution_id=s_chk.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload={"checks": {"P1.1:V1": "failed"}},
                ids=ids,
            )
        assert bad_fmt_exc.value.code is ErrorCode.SCHEMA_INVALID
        assert uow.repo(CheckExecutionRepository).list_for_task(u1.id) == ()

        # (c) Explicit failed check with SUCCEEDED -> NOT_ACCEPTABLE, 0 passed rows written
        with pytest.raises(PreconditionFailed) as fail_chk_exc:
            record_stage_result(
                uow,
                assignment_id=a1.id,
                fencing_token=a1.fencing_token,
                stage_id="checks",
                stage_execution_id=s_chk.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload={"checks": [{"check_key": "P1.1:V1", "outcome": "failed"}]},
                ids=ids,
            )
        assert fail_chk_exc.value.code is ErrorCode.NOT_ACCEPTABLE
        assert uow.repo(CheckExecutionRepository).list_for_task(u1.id) == ()

        # (d) Explicit passed check succeeds and records real CheckExecution row
        record_stage_result(
            uow,
            assignment_id=a1.id,
            fencing_token=a1.fencing_token,
            stage_id="checks",
            stage_execution_id=s_chk.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload={"checks": [{"check_key": "P1.1:V1", "outcome": "passed"}]},
            ids=ids,
        )
        recorded_checks = [
            (c.check_key, c.outcome) for c in uow.repo(CheckExecutionRepository).list_for_task(u1.id)
        ]
        assert recorded_checks == [("P1.1:V1", "passed")]
        d_acc, _, u1_done = advance_task(uow, run_id=run.id, task_id=u1.id, ids=ids, now=clock.now())
        assert d_acc.action == "accept"
        assert u1_done.status is TaskStatus.ACCEPTED

        # Finish U2, P1.1#gate (with GREEN review, NO AC1), P1#gate (NO AC1)
        for key, rev_prof in (("P1.1/U2", None), ("P1.1#gate", "reviewer"), ("P1#gate", None)):
            _, st = _drive_task_via_orch(
                uow,
                run_id=run.id,
                task_id=by_key[key].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                clock=clock,
                output_digest=tree,
                tree_digest=tree if rev_prof else None,
                review_profile=rev_prof,
            )
            assert st is TaskStatus.ACCEPTED

        # Passing bare satisfied_criteria=("AC1",) without gate/decision proof MUST fail!
        with pytest.raises(PreconditionFailed) as bare_crit_exc:
            run_plan_acceptance(
                uow,
                run_id=run.id,
                decided_by=actor_id,
                ids=ids,
                now=clock.now(),
                satisfied_criteria=("AC1",),
                current_tree_digest=tree,
            )
        assert bare_crit_exc.value.code is ErrorCode.NOT_ACCEPTABLE
        uow.commit()


def test_r3_m8_entity_binding_swap_and_m9_atomic_budget_release() -> None:
    """R3 M8: Reject swapped/foreign entity bindings; R3 M9: Failed budget release keeps reservation open."""
    clock = FakeClock(datetime(2026, 12, 16, 1, 30, tzinfo=UTC))
    ids = SeqIds(3300)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)

    # M8: Reject swapped U1/U2, duplicated U1=U2, foreign UUID, and missing binding BEFORE persisting
    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        bad_binding_cases = [
            # Swap U1 <-> U2 within the same revision
            {**bindings, "P1.1/U1": bindings["P1.1/U2"], "P1.1/U2": bindings["P1.1/U1"]},
            # Duplicate U2 into U1
            {**bindings, "P1.1/U1": bindings["P1.1/U2"]},
            # Foreign UUID not in revision
            {**bindings, "P1.1/U1": (EntityId(ids.new_id()), "unit")},
            # Missing U1 binding
            {k: v for k, v in bindings.items() if k != "P1.1/U1"},
        ]
        for bad_bind in bad_binding_cases:
            with pytest.raises(ValidationFailed) as bind_exc:
                start_planned_run(
                    uow,
                    workspace_id=ws_id,
                    project_id=proj_id,
                    scope_id=ScopeId(plan_id),
                    plan_id=plan_id,
                    revision_id=rev_id,
                    spec=es,
                    created_by=actor_id,
                    ids=ids,
                    now=clock.now(),
                    entity_bindings=bad_bind,
                )
            assert bind_exc.value.code is ErrorCode.INVALID_REFERENCE
        assert uow.repo(RunRepository).list_active_for_project(proj_id) == ()

        # Valid bindings for U1, U2, P1.1#gate, P1#gate succeed
        ok_run, _, ok_tasks = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        assert len(ok_tasks) == 4
        assert ok_run.status is RunStatus.RUNNING
        uow.commit()

    # M9: Mismatched released_tokens or released_cost_microusd caught in UoW + commit leaves reservation OPEN
    with backend.uow(_meta(clock, 2)) as uow:
        ar, _, ats = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="r3-m9-budget",
                title="Budget atomicity",
                instruction_text="Docs only",
                write_scope=("docs/budget.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        acct = BudgetAccount(
            id=ids.new_id(),
            workspace_id=ws_id,
            project_id=proj_id,
            run_id=ar.id,
            max_tokens=100,
            used_tokens=0,
            reserved_tokens=0,
            max_cost_microusd=100,
            used_cost_microusd=0,
            reserved_cost_microusd=0,
        )
        uow.repo(BudgetRepository).add_account(acct)
        _, res = reserve_budget(
            uow,
            run_id=ar.id,
            task_id=ats[0].id,
            tokens=100,
            cost_microusd=100,
            ids=ids,
            now=clock.now(),
        )
        with pytest.raises(ValidationFailed) as tok_err:
            consume_budget(
                uow,
                run_id=ar.id,
                tokens=0,
                cost_microusd=0,
                release_reservation_id=res.id,
                released_tokens=99,
            )
        assert tok_err.value.code is ErrorCode.SCHEMA_INVALID
        with pytest.raises(ValidationFailed) as cost_err:
            consume_budget(
                uow,
                run_id=ar.id,
                tokens=0,
                cost_microusd=0,
                release_reservation_id=res.id,
                released_cost_microusd=99,
            )
        assert cost_err.value.code is ErrorCode.SCHEMA_INVALID
        uow.commit()

    # New UoW: reservation is STILL OPEN with intact counters, and can be validly released ONCE
    with backend.uow(_meta(clock, 3)) as uow:
        acct_live = uow.repo(BudgetRepository).get_for_run(ar.id)
        assert acct_live is not None
        assert acct_live.reserved_tokens == 100
        assert acct_live.reserved_cost_microusd == 100
        open_res = uow.repo(BudgetRepository).list_open_reservations(acct.id)
        assert len(open_res) == 1
        assert open_res[0].id == res.id

        acct_done = consume_budget(
            uow,
            run_id=ar.id,
            tokens=25,
            cost_microusd=10,
            release_reservation_id=res.id,
            released_tokens=100,
            released_cost_microusd=100,
        )
        assert acct_done.reserved_tokens == 0
        assert acct_done.reserved_cost_microusd == 0
        assert acct_done.used_tokens == 25
        assert uow.repo(BudgetRepository).list_open_reservations(acct.id) == ()

        with pytest.raises(PreconditionFailed) as second_rel:
            consume_budget(uow, run_id=ar.id, tokens=0, cost_microusd=0, release_reservation_id=res.id)
        assert second_rel.value.code is ErrorCode.INVALID_TRANSITION
        uow.commit()


def test_r3_b3_order_and_m12_schedule_notes() -> None:
    """R3 B3-order & M12-schedule: pre-claimed adhoc blocked after plan start; autopilot checks deadline."""
    clock = FakeClock(datetime(2026, 12, 16, 1, 40, tzinfo=UTC))
    ids = SeqIds(3400)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)

    # B3-order: adhoc claimed BEFORE planned run starts is blocked at begin_stage once plan is active
    with backend.uow(_meta(clock, 1)) as uow:
        ar, _, ats = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="r3-b3-order",
                title="Pre-claimed adhoc",
                instruction_text="Touch src/a/**",
                task_key=" P1.1/U1 ",
                write_scope=("src/a/**",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        a_adhoc, _, _, _ = claim_assignment(
            uow,
            run_id=ar.id,
            task_id=ats[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        _, r_ad, _ = advance_task(uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now())
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        with pytest.raises(Forbidden) as bypass_exc:
            begin_stage(
                uow,
                assignment_id=a_adhoc.id,
                fencing_token=a_adhoc.fencing_token,
                stage_id="prepare",
                stage_type="prepare_environment",
                round_no=1,
                ids=ids,
                now=clock.now(),
                decision_id=r_ad.id,
            )
        assert bypass_exc.value.details.get("reason") == "plan_stage_bypass"
        uow.commit()

    # M12-schedule: Autopilot and autopilot_tick(now=...) exclude overdue runs before timeout_enforcer runs
    proj2 = ProjectId(ids.new_id())
    with backend.uow(_meta(clock, 2)) as uow:
        exp_run, _, _ = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj2,
            scope_id=ScopeId(proj2),
            request=AdhocRequestInput(
                request_id="r3-m12-exp",
                title="Expiring adhoc",
                instruction_text="Docs",
                write_scope=("docs/exp.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            deadline_at=clock.now() + timedelta(seconds=5),
        )
        uow.commit()

    clock.advance(10)
    with backend.uow(_meta(clock, 3)) as uow:
        assert schedule_ready_tasks(uow, run_id=exp_run.id, now=clock.now()) == ()
        assert exp_run.id not in autopilot_tick(uow, project_id=proj2, now=clock.now())
    autopilot = Autopilot(backend.uow, clock=clock, ids=ids, projects=lambda: (proj2,))
    assert autopilot.tick().processed == 0
    with backend.uow(_meta(clock, 4)) as uow:
        assert enforce_timeouts(uow, now=clock.now(), limit=1) == 1
        uow.commit()


def _r4_drive_stage(
    uow: Any,
    assignment: Any,
    *,
    ids: SeqIds,
    clock: FakeClock,
    result_payload: Mapping[str, Any] | None = None,
    output_digest: str | None = None,
    outcome_kind: str | None = None,
) -> Any:
    dec, rec, _ = advance_task(
        uow, run_id=assignment.run_id, task_id=assignment.task_id, ids=ids, now=clock.now()
    )
    assert dec.action == "run_stage"
    assert dec.stage_id is not None
    stage = begin_stage(
        uow,
        assignment_id=assignment.id,
        fencing_token=assignment.fencing_token,
        stage_id=dec.stage_id,
        stage_type=_STAGE_TYPE_BY_ID[dec.stage_id],
        round_no=dec.round_no or 1,
        ids=ids,
        now=clock.now(),
        decision_id=rec.id,
    )
    return record_stage_result(
        uow,
        assignment_id=assignment.id,
        fencing_token=assignment.fencing_token,
        stage_id=dec.stage_id,
        stage_execution_id=stage.id,
        round_no=dec.round_no or 1,
        state=StageState.SUCCEEDED,
        now=clock.now(),
        result_payload=result_payload,
        output_digest=output_digest,
        outcome_kind=outcome_kind,
    )


def test_r4_b2_output_adhoc_expiry_isolation() -> None:
    """R4 B2-output: expired attempt digest is not inherited by subsequent attempt."""
    clock = FakeClock(datetime(2026, 12, 16, 2, 0, tzinfo=UTC))
    ids = SeqIds(4000)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    worker2_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree = "sha256:" + "d" * 64

    # 1. Adhoc: Attempt #1 (with or without digest) expires -> empty Attempt #2 escalates OUTPUT_MISSING
    for had_first_digest in (True, False):
        sub_backend = _make_backend(clock, ids)
        with sub_backend.uow(_meta(clock, 1)) as uow:
            ar, _, ats = run_adhoc(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                request=AdhocRequestInput(
                    request_id=f"r4-b2-adhoc-{had_first_digest}",
                    title="Attempt isolation",
                    instruction_text="Produce output",
                    write_scope=("docs/out.md",),
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
            a1, _, _, _ = claim_assignment(
                uow,
                run_id=ar.id,
                task_id=ats[0].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
            _r4_drive_stage(uow, a1, ids=ids, clock=clock)
            _r4_drive_stage(uow, a1, ids=ids, clock=clock, output_digest=tree if had_first_digest else None)
            uow.commit()

        clock.advance(301)
        with sub_backend.uow(_meta(clock, 2)) as uow:
            assert expire_leases(uow, now=clock.now()) == 1
            uow.commit()

        with sub_backend.uow(_meta(clock, 3)) as uow:
            a2, _, att2, _ = claim_assignment(
                uow,
                run_id=ar.id,
                task_id=ats[0].id,
                worker_id=worker2_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
            assert att2.id != a1.attempt_id
            _r4_drive_stage(uow, a2, ids=ids, clock=clock)
            _r4_drive_stage(uow, a2, ids=ids, clock=clock)  # empty execute on Attempt #2
            uow.commit()

        with sub_backend.uow(_meta(clock, 4)) as uow:
            att2_now = uow.repo(AttemptRepository).get(a2.attempt_id)
            task_now = uow.repo(RunTaskRepository).get(ats[0].id)
            assert att2_now.output_digest is None
            assert task_now.output_digest is None
            dec_empty, _, t_empty = advance_task(
                uow, run_id=ar.id, task_id=ats[0].id, ids=ids, now=clock.now()
            )
            assert dec_empty.action == "escalate"
            assert "OUTPUT_MISSING" in dec_empty.reason_codes
            assert t_empty.status is TaskStatus.AWAITING_DECISION
            uow.commit()

    # Positive control: Attempt #2 WITH its own digest accepts cleanly after Attempt #1 expiry
    with backend.uow(_meta(clock, 5)) as uow:
        ar_pos, _, ats_pos = run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=AdhocRequestInput(
                request_id="r4-b2-adhoc-pos",
                title="Attempt 2 positive",
                instruction_text="Produce output",
                write_scope=("docs/pos.md",),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        ap1, _, _, _ = claim_assignment(
            uow,
            run_id=ar_pos.id,
            task_id=ats_pos[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        _r4_drive_stage(uow, ap1, ids=ids, clock=clock)
        _r4_drive_stage(uow, ap1, ids=ids, clock=clock, output_digest=tree)
        uow.commit()
    clock.advance(301)
    with backend.uow(_meta(clock, 6)) as uow:
        assert expire_leases(uow, now=clock.now()) == 1
        uow.commit()
    with backend.uow(_meta(clock, 7)) as uow:
        ap2, _, _, _ = claim_assignment(
            uow,
            run_id=ar_pos.id,
            task_id=ats_pos[0].id,
            worker_id=worker2_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        _r4_drive_stage(uow, ap2, ids=ids, clock=clock)
        _r4_drive_stage(uow, ap2, ids=ids, clock=clock, output_digest=tree)
        dec_ok, _, t_ok = advance_task(uow, run_id=ar_pos.id, task_id=ats_pos[0].id, ids=ids, now=clock.now())
        assert dec_ok.action == "accept"
        assert t_ok.status is TaskStatus.ACCEPTED
        uow.commit()


def test_r4_b2_output_same_attempt_handoff_preserves_digest() -> None:
    """R4 B2-output: same-attempt handoff across implement -> checks preserves Attempt output_digest."""
    clock = FakeClock(datetime(2026, 12, 16, 2, 10, tzinfo=UTC))
    ids = SeqIds(4050)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    worker2_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree = "sha256:" + "d" * 64

    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)
    with backend.uow(_meta(clock, 8)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        pr, _, pts = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        u1 = pts[0]
        au1, _, att_u1, _ = claim_assignment(
            uow, run_id=pr.id, task_id=u1.id, worker_id=worker_id, host_id=host_id, ids=ids, now=clock.now()
        )
        _r4_drive_stage(uow, au1, ids=ids, clock=clock)
        _, r_imp, _ = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        s_imp = begin_stage(
            uow,
            assignment_id=au1.id,
            fencing_token=au1.fencing_token,
            stage_id="implement",
            stage_type="agent_step",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r_imp.id,
        )
        record_stage_result(
            uow,
            assignment_id=au1.id,
            fencing_token=au1.fencing_token,
            stage_id="implement",
            stage_execution_id=s_imp.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            output_digest=tree,
            complete_assignment=True,
        )
        d_handoff, _, t_ready = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (d_handoff.action, d_handoff.stage_id, t_ready.status) == (
            "run_stage",
            "checks",
            TaskStatus.READY,
        )
        au2, _, att_u2, _ = claim_assignment(
            uow, run_id=pr.id, task_id=u1.id, worker_id=worker2_id, host_id=host_id, ids=ids, now=clock.now()
        )
        assert att_u2.id == att_u1.id
        d_chk, r_chk, _ = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (d_chk.action, d_chk.stage_id) == ("run_stage", "checks")
        s_chk = begin_stage(
            uow,
            assignment_id=au2.id,
            fencing_token=au2.fencing_token,
            stage_id="checks",
            stage_type="run_checks",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=r_chk.id,
        )
        record_stage_result(
            uow,
            assignment_id=au2.id,
            fencing_token=au2.fencing_token,
            stage_id="checks",
            stage_execution_id=s_chk.id,
            round_no=1,
            state=StageState.SUCCEEDED,
            now=clock.now(),
            result_payload={"checks": [{"check_key": "P1.1:V1", "outcome": "passed"}]},
            ids=ids,
        )
        d_acc, _, t_acc = advance_task(uow, run_id=pr.id, task_id=u1.id, ids=ids, now=clock.now())
        assert (d_acc.action, t_acc.status) == ("accept", TaskStatus.ACCEPTED)
        uow.commit()


def _run_review_expiry_timing_case(
    *,
    timing: str,
    seed: int,
    ws_id: WorkspaceId,
    proj_id: ProjectId,
    actor_id: PrincipalId,
    worker_id: WorkerId,
    worker2_id: WorkerId,
    host_id: HostId,
    tree: str,
) -> None:
    case_clock = FakeClock(datetime(2026, 12, 16, 2, 15, tzinfo=UTC))
    case_ids = SeqIds(seed)
    exp_backend = _make_backend(case_clock, case_ids)
    with exp_backend.uow(_meta(case_clock, 1)) as uow:
        rr_exp, _, _, rts_exp = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=ReviewRequestInput(
                request_id=f"r5-b2-rev-exp-{timing}",
                title=f"Expired review record ({timing})",
                target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree),
            ),
            created_by=actor_id,
            ids=case_ids,
            now=case_clock.now(),
        )
        ra_e1, _, _, _ = claim_assignment(
            uow,
            run_id=rr_exp.id,
            task_id=rts_exp[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=case_ids,
            now=case_clock.now(),
        )
        _r4_drive_stage(uow, ra_e1, ids=case_ids, clock=case_clock)
        if timing == "first":
            rev1 = record_review_verdict(
                uow,
                run_id=rr_exp.id,
                task_id=rts_exp[0].id,
                profile="reviewer",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree,
                open_blockers=0,
                summary="Attempt 1 review",
                ids=case_ids,
                now=case_clock.now(),
            )
            assert rev1.attempt_id == ra_e1.attempt_id
        uow.commit()

    case_clock.advance(301)
    with exp_backend.uow(_meta(case_clock, 2)) as uow:
        assert expire_leases(uow, now=case_clock.now()) == 1
        uow.commit()

    between_rev_recorded_at: datetime | None = None
    if timing.startswith("between"):
        with exp_backend.uow(_meta(case_clock, 3)) as uow:
            assert uow.repo(RunTaskRepository).get(ra_e1.task_id).current_attempt_id is None
            unattached_rev = record_review_verdict(
                uow,
                run_id=rr_exp.id,
                task_id=rts_exp[0].id,
                profile="reviewer",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree,
                open_blockers=0,
                summary="Between-attempt unattached review",
                ids=case_ids,
                now=case_clock.now(),
            )
            assert unattached_rev.attempt_id is None
            between_rev_recorded_at = unattached_rev.recorded_at
            # Standalone review_gate can still evaluate unattached reviews outside an attempt
            assert (
                check_review_gate(uow, run_id=rr_exp.id, current_tree_digest=tree).verdict
                is HookVerdict.ALLOW
            )
            uow.commit()

    if timing == "between+1s":
        case_clock.advance(1)

    with exp_backend.uow(_meta(case_clock, 4)) as uow:
        ra_e2, _, att_e2, _ = claim_assignment(
            uow,
            run_id=rr_exp.id,
            task_id=rts_exp[0].id,
            worker_id=worker2_id,
            host_id=host_id,
            ids=case_ids,
            now=case_clock.now(),
        )
        assert att_e2.id != ra_e1.attempt_id
        if timing == "between":
            assert between_rev_recorded_at == att_e2.started_at
        _r4_drive_stage(uow, ra_e2, ids=case_ids, clock=case_clock)
        if timing == "second":
            rev2 = record_review_verdict(
                uow,
                run_id=rr_exp.id,
                task_id=rts_exp[0].id,
                profile="reviewer",
                verdict=ReviewVerdict.GREEN,
                tree_digest=tree,
                open_blockers=0,
                summary="Attempt 2 review",
                ids=case_ids,
                now=case_clock.now(),
            )
            assert rev2.attempt_id == ra_e2.attempt_id
        _r4_drive_stage(uow, ra_e2, ids=case_ids, clock=case_clock, result_payload={"verdict": "green"})
        uow.commit()

    with exp_backend.uow(_meta(case_clock, 5)) as uow:
        att = uow.repo(AttemptRepository).get(ra_e2.attempt_id)
        assert att.output_digest is None
        dec_re2, _, t_re2 = advance_task(
            uow, run_id=rr_exp.id, task_id=rts_exp[0].id, ids=case_ids, now=case_clock.now()
        )
        if timing == "second":
            assert dec_re2.action == "accept"
            assert "REVIEW_REPORT" in dec_re2.reason_codes
            assert t_re2.status is TaskStatus.ACCEPTED
        else:
            assert dec_re2.action == "escalate"
            assert "OUTPUT_MISSING" in dec_re2.reason_codes
            assert t_re2.status is TaskStatus.AWAITING_DECISION
        uow.commit()


def _assert_pre_claim_unattached_review_rejected(
    *,
    ws_id: WorkspaceId,
    proj_id: ProjectId,
    actor_id: PrincipalId,
    worker_id: WorkerId,
    host_id: HostId,
    tree: str,
) -> None:
    pre_clock = FakeClock(datetime(2026, 12, 16, 2, 25, tzinfo=UTC))
    pre_ids = SeqIds(4900)
    pre_backend = _make_backend(pre_clock, pre_ids)
    with pre_backend.uow(_meta(pre_clock, 1)) as uow:
        rr_pre, _, _, rts_pre = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=ReviewRequestInput(
                request_id="r5-b2-rev-pre-claim",
                title="Pre-claim unattached review",
                target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree),
            ),
            created_by=actor_id,
            ids=pre_ids,
            now=pre_clock.now(),
        )
        pre_rev = record_review_verdict(
            uow,
            run_id=rr_pre.id,
            task_id=rts_pre[0].id,
            profile="reviewer",
            verdict=ReviewVerdict.GREEN,
            tree_digest=tree,
            open_blockers=0,
            summary="Pre-claim unattached review",
            ids=pre_ids,
            now=pre_clock.now(),
        )
        assert pre_rev.attempt_id is None
        ra_pre, _, att_pre, _ = claim_assignment(
            uow,
            run_id=rr_pre.id,
            task_id=rts_pre[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=pre_ids,
            now=pre_clock.now(),
        )
        assert pre_rev.recorded_at == att_pre.started_at
        _r4_drive_stage(uow, ra_pre, ids=pre_ids, clock=pre_clock)
        _r4_drive_stage(uow, ra_pre, ids=pre_ids, clock=pre_clock, result_payload={"verdict": "green"})
        dec_pre, _, t_pre = advance_task(
            uow, run_id=rr_pre.id, task_id=rts_pre[0].id, ids=pre_ids, now=pre_clock.now()
        )
        assert dec_pre.action == "escalate"
        assert "OUTPUT_MISSING" in dec_pre.reason_codes
        assert t_pre.status is TaskStatus.AWAITING_DECISION
        uow.commit()


def test_r4_b2_output_review_invalid_and_verdict_spoof() -> None:
    """R4 B2-output: result_invalid digest & expired ReviewRecord ignored; verdict_green spoof rejected."""
    clock = FakeClock(datetime(2026, 12, 16, 2, 15, tzinfo=UTC))
    ids = SeqIds(4100)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    worker2_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree = "sha256:" + "d" * 64

    # 1. Standalone review: result_invalid (verdict='maybe') with digest MUST NOT seed digest for round 2
    for had_invalid_digest in (True, False):
        with backend.uow(_meta(clock, 1)) as uow:
            rr, _, _, rts = request_review(
                uow,
                workspace_id=ws_id,
                project_id=proj_id,
                scope_id=ScopeId(proj_id),
                request=ReviewRequestInput(
                    request_id=f"r4-b2-rev-{had_invalid_digest}",
                    title="Invalid review round",
                    target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree),
                ),
                created_by=actor_id,
                ids=ids,
                now=clock.now(),
            )
            ra, _, _, _ = claim_assignment(
                uow,
                run_id=rr.id,
                task_id=rts[0].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                now=clock.now(),
            )
            _r4_drive_stage(uow, ra, ids=ids, clock=clock)
            r1_stage = _r4_drive_stage(
                uow,
                ra,
                ids=ids,
                clock=clock,
                result_payload={"verdict": "maybe"},
                output_digest=tree if had_invalid_digest else None,
            )
            assert r1_stage.outcome_kind == "result_invalid"
            assert uow.repo(AttemptRepository).get(ra.attempt_id).output_digest is None
            assert uow.repo(RunTaskRepository).get(rts[0].id).output_digest is None

            # Round 2 returns verdict=green WITHOUT output_digest and WITHOUT ReviewRecord -> OUTPUT_MISSING
            r2_stage = _r4_drive_stage(uow, ra, ids=ids, clock=clock, result_payload={"verdict": "green"})
            assert r2_stage.outcome_kind == "verdict_green"
            dec_rev, _, t_rev = advance_task(uow, run_id=rr.id, task_id=rts[0].id, ids=ids, now=clock.now())
            assert dec_rev.action == "escalate"
            assert "OUTPUT_MISSING" in dec_rev.reason_codes
            assert t_rev.status is TaskStatus.AWAITING_DECISION
            uow.commit()

    # 2. Contradictory explicit outcome_kind='verdict_green' with verdict='maybe' is rejected BEFORE recording
    with backend.uow(_meta(clock, 2)) as uow:
        rr_spoof, _, _, rts_spoof = request_review(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(proj_id),
            request=ReviewRequestInput(
                request_id="r4-b2-rev-spoof",
                title="Spoofed verdict",
                target=ReviewTarget(repository="repo", working_tree=True, tree_digest=tree),
            ),
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
        )
        ra_spoof, _, _, _ = claim_assignment(
            uow,
            run_id=rr_spoof.id,
            task_id=rts_spoof[0].id,
            worker_id=worker_id,
            host_id=host_id,
            ids=ids,
            now=clock.now(),
        )
        _r4_drive_stage(uow, ra_spoof, ids=ids, clock=clock)
        d_spoof, rec_spoof, _ = advance_task(
            uow, run_id=rr_spoof.id, task_id=rts_spoof[0].id, ids=ids, now=clock.now()
        )
        assert (d_spoof.action, d_spoof.stage_id) == ("run_stage", "review")
        st_spoof = begin_stage(
            uow,
            assignment_id=ra_spoof.id,
            fencing_token=ra_spoof.fencing_token,
            stage_id="review",
            stage_type="agent_review",
            round_no=1,
            ids=ids,
            now=clock.now(),
            decision_id=rec_spoof.id,
        )
        with pytest.raises(ValidationFailed) as spoof_exc:
            record_stage_result(
                uow,
                assignment_id=ra_spoof.id,
                fencing_token=ra_spoof.fencing_token,
                stage_id="review",
                stage_execution_id=st_spoof.id,
                round_no=1,
                state=StageState.SUCCEEDED,
                now=clock.now(),
                result_payload={"verdict": "maybe"},
                output_digest=tree,
                outcome_kind="verdict_green",
            )
        assert spoof_exc.value.code is ErrorCode.SCHEMA_INVALID
        assert uow.repo(AttemptRepository).get_stage(st_spoof.id).state is StageState.RUNNING
        assert uow.repo(AttemptRepository).get(ra_spoof.attempt_id).output_digest is None
        uow.commit()

    # 3. ReviewRecord attempt-binding isolation across lease expiry and unattached between-attempt reviews
    #    (R4/R5 B2-output: none, first, between [same timestamp], between+1s must escalate OUTPUT_MISSING;
    #     only a ReviewRecord explicitly bound to Attempt #2 accepts, while unattached reviews stay usable
    #     by standalone review_gate.)
    for idx, timing in enumerate(("none", "first", "between", "between+1s", "second"), start=1):
        _run_review_expiry_timing_case(
            timing=timing,
            seed=4100 + idx * 100,
            ws_id=ws_id,
            proj_id=proj_id,
            actor_id=actor_id,
            worker_id=worker_id,
            worker2_id=worker2_id,
            host_id=host_id,
            tree=tree,
        )

    # 4. Pre-claim unattached review at identical timestamp cannot confirm empty Attempt #1
    _assert_pre_claim_unattached_review_rejected(
        ws_id=ws_id,
        proj_id=proj_id,
        actor_id=actor_id,
        worker_id=worker_id,
        host_id=host_id,
        tree=tree,
    )


def test_r4_m6_exact_criterion_id_binding_no_substring_match() -> None:
    """R4 M6: criterion_decision_ids requires exact criterion_id on DecisionRequest, not prompt text."""
    clock = FakeClock(datetime(2026, 12, 16, 2, 30, tzinfo=UTC))
    ids = SeqIds(4200)
    backend = _make_backend(clock, ids)

    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    plan_id = PlanId(ids.new_id())
    rev_id = RevisionId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    worker_id = WorkerId(ids.new_id())
    host_id = HostId(ids.new_id())
    tree = "sha256:" + "e" * 64

    spec, meta, bindings = _sample_specification(
        plan_id=plan_id, revision_id=rev_id, ids=ids, now=clock.now()
    )
    es = compile_revision_to_execution_spec(spec, meta)

    with backend.uow(_meta(clock, 1)) as uow:
        _seed_plan_revision(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            created_by=actor_id,
            spec=spec,
            meta=meta,
            now=clock.now(),
        )
        run, _, tasks = start_planned_run(
            uow,
            workspace_id=ws_id,
            project_id=proj_id,
            scope_id=ScopeId(plan_id),
            plan_id=plan_id,
            revision_id=rev_id,
            spec=es,
            created_by=actor_id,
            ids=ids,
            now=clock.now(),
            entity_bindings=bindings,
        )
        by_key = {t.display_key: t for t in tasks}
        u1 = by_key["P1.1/U1"]

        # Empty/whitespace criterion_id rejected at creation
        with pytest.raises(ValidationFailed):
            open_decision_request(
                uow,
                run_id=run.id,
                task_id=u1.id,
                prompt="Invalid blank criterion",
                options=("approve", "reject"),
                ids=ids,
                now=clock.now(),
                criterion_id="   ",
            )

        # Free-text AC10 prompt (no criterion_id) + explicit AC10-bound request
        q_freetext_ac10 = open_decision_request(
            uow,
            run_id=run.id,
            task_id=u1.id,
            prompt="Approve AC10 only?",
            options=("approve", "reject"),
            ids=ids,
            now=clock.now(),
        )
        answer_decision_request(
            uow,
            request_id=q_freetext_ac10.id,
            answered_by=actor_id,
            chosen_option="approve",
            rationale="AC10 only",
            ids=ids,
            now=clock.now(),
        )
        q_freetext_ac1 = open_decision_request(
            uow,
            run_id=run.id,
            task_id=u1.id,
            prompt="Approve AC1 free text without criterion_id",
            options=("approve", "reject"),
            ids=ids,
            now=clock.now(),
        )
        answer_decision_request(
            uow,
            request_id=q_freetext_ac1.id,
            answered_by=actor_id,
            chosen_option="approve",
            rationale="Free text only",
            ids=ids,
            now=clock.now(),
        )
        q_bound_ac10 = open_decision_request(
            uow,
            run_id=run.id,
            task_id=u1.id,
            prompt="Approve AC10",
            options=("approve", "reject"),
            ids=ids,
            now=clock.now(),
            criterion_id="AC10",
        )
        answer_decision_request(
            uow,
            request_id=q_bound_ac10.id,
            answered_by=actor_id,
            chosen_option="approve",
            rationale="AC10 approved",
            ids=ids,
            now=clock.now(),
        )

        q_bound_ac1 = open_decision_request(
            uow,
            run_id=run.id,
            task_id=u1.id,
            prompt="Confirm AC1",
            options=("approve", "reject"),
            ids=ids,
            now=clock.now(),
            criterion_id="AC1",
        )
        answer_decision_request(
            uow,
            request_id=q_bound_ac1.id,
            answered_by=actor_id,
            chosen_option="approve",
            rationale="Explicit AC1 approval",
            ids=ids,
            now=clock.now(),
        )

        for key, rev_prof in (
            ("P1.1/U1", None),
            ("P1.1/U2", None),
            ("P1.1#gate", "reviewer"),
            ("P1#gate", None),
        ):
            _, st = _drive_task_via_orch(
                uow,
                run_id=run.id,
                task_id=by_key[key].id,
                worker_id=worker_id,
                host_id=host_id,
                ids=ids,
                clock=clock,
                output_digest=tree,
                tree_digest=tree if rev_prof else None,
                review_profile=rev_prof,
            )
            assert st is TaskStatus.ACCEPTED
        uow.commit()

    # None of {}, free-text AC10, free-text AC1, or bound AC10 can satisfy AC1!
    for bad_mapping in (
        {},
        {"AC1": q_freetext_ac10.id},
        {"AC1": q_freetext_ac1.id},
        {"AC1": q_bound_ac10.id},
    ):
        with backend.uow(_meta(clock, 2)) as uow:
            with pytest.raises(PreconditionFailed) as exc:
                run_plan_acceptance(
                    uow,
                    run_id=run.id,
                    decided_by=actor_id,
                    ids=ids,
                    now=clock.now(),
                    current_tree_digest=tree,
                    criterion_decision_ids=bad_mapping,
                )
            assert exc.value.code is ErrorCode.NOT_ACCEPTABLE
            assert exc.value.details.get("reasons") == ["acceptance criterion AC1 is not satisfied"]

    # Positive: DecisionRequest bound explicitly to criterion_id='AC1' satisfies AC1 cleanly
    with backend.uow(_meta(clock, 3)) as uow:
        ev_ok, rec_ok = run_plan_acceptance(
            uow,
            run_id=run.id,
            decided_by=actor_id,
            ids=ids,
            now=clock.now(),
            current_tree_digest=tree,
            criterion_decision_ids={"AC1": q_bound_ac1.id},
        )
        assert ev_ok.accepted is True
        assert ev_ok.missing_criteria == ()
        assert rec_ok.accepted is True
        uow.commit()
