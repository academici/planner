"""Unit tests for optional planner modules (knowledge, learning, exports) and planner.plugins."""

from __future__ import annotations

import pathlib
import tomllib
from collections.abc import Iterable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast, override
from uuid import UUID, uuid4

import pytest

from planner.application_bus.registry import BusRegistry, CommandSpec, QuerySpec
from planner.background.learning_recompute import LearningRecompute
from planner.background.memory_expirer import MemoryExpirer
from planner.background.vault_push import VaultPush
from planner.kernel.clock import Clock
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.module_manifest import ModuleManifest
from planner.modules.access.module import MODULE as ACCESS_MODULE
from planner.modules.execution.module import MODULE as EXECUTION_MODULE
from planner.modules.exports.module import MODULE as EXPORTS_MODULE
from planner.modules.knowledge.module import MODULE as KNOWLEDGE_MODULE
from planner.modules.learning.module import MODULE as LEARNING_MODULE
from planner.modules.planning.module import MODULE as PLANNING_MODULE
from planner.platform.schema.registry import DRAFT_2020_12, SchemaRegistry
from planner.plugin_api import (
    API_VERSION,
    CONTROL_PLANE_COMPONENT_KINDS,
    ComponentKind,
    ComponentSpec,
    PluginContext,
    PluginManifest,
    Side,
    requires_planner_matches,
    validate_manifest,
)

_EXPECTED_KINDS = frozenset(
    {
        "stage_handler",
        "blob_backend",
        "event_sink",
        "exporter",
        "knowledge_source",
        "research_source",
    }
)

_EXCLUDED_KINDS = (
    "runtime",
    "isolation",
    "check_runner",
    "integration_target",
    "secret_resolver",
    "token_estimator",
)


def _dummy_schema(urn: str) -> dict[str, Any]:
    return {
        "$schema": DRAFT_2020_12,
        "$id": urn,
        "type": "object",
        "additionalProperties": True,
    }


def _collect_urns(manifests: Iterable[ModuleManifest]) -> dict[str, dict[str, Any]]:
    docs: dict[str, dict[str, Any]] = {}
    for manifest in manifests:
        for op in cast("Iterable[CommandSpec | QuerySpec]", (*manifest.commands, *manifest.queries)):
            for model in (op.dto, op.result):
                urn = getattr(model, "SCHEMA_URN", None)
                if isinstance(urn, str) and urn not in docs:
                    docs[urn] = _dummy_schema(urn)
        for event in manifest.events:
            urn = getattr(event, "event_type", None) or getattr(event, "SCHEMA_URN", None)
            if isinstance(urn, str) and urn not in docs:
                docs[urn] = _dummy_schema(urn)
    return docs


def _all_permissions(manifests: Iterable[ModuleManifest]) -> frozenset[str]:
    perms: set[str] = set()
    for manifest in manifests:
        perms.update(manifest.permissions)
        for op in cast("Iterable[CommandSpec | QuerySpec]", (*manifest.commands, *manifest.queries)):
            if op.permission is not None:
                perms.add(op.permission)
            perms.update(op.permission_alternatives)
    return frozenset(perms)


def _build_registry(*, disabled: frozenset[str] = frozenset()) -> BusRegistry:
    manifests = (
        ACCESS_MODULE,
        PLANNING_MODULE,
        EXECUTION_MODULE,
        KNOWLEDGE_MODULE,
        LEARNING_MODULE,
        EXPORTS_MODULE,
    )
    schemas = SchemaRegistry.from_documents(_collect_urns(manifests))
    return BusRegistry.build(
        manifests,
        schemas=schemas,
        permission_catalog=_all_permissions(manifests),
        disabled_modules=disabled,
    )


def test_optional_module_manifests_metadata() -> None:
    assert KNOWLEDGE_MODULE.optional is True
    assert KNOWLEDGE_MODULE.db_schema == "planner_knowledge"
    assert LEARNING_MODULE.optional is True
    assert LEARNING_MODULE.db_schema == "planner_learning"
    assert EXPORTS_MODULE.optional is True
    assert EXPORTS_MODULE.db_schema == "planner_exports"


def test_all_optional_modules_enabled_register_handlers_and_subscribers() -> None:
    registry = _build_registry()
    assert registry.disabled_modules() == frozenset()

    assert registry.command_by_name("knowledge.remember").name == "knowledge.remember"
    assert registry.query_by_name("knowledge.list_lessons").name == "knowledge.list_lessons"

    assert registry.command_by_name("learning.record_activity").name == "learning.record_activity"
    assert registry.query_by_name("learning.list_candidates").name == "learning.list_candidates"

    assert registry.command_by_name("exports.record_note_written").name == "exports.record_note_written"
    assert registry.query_by_name("exports.list_pending_notes").name == "exports.list_pending_notes"

    subscriber_ids = {s.consumer_id for s in registry.subscribers()}
    assert any(cid.startswith("learning.") for cid in subscriber_ids)
    assert any(cid.startswith("exports.") for cid in subscriber_ids)


@pytest.mark.parametrize(
    ("module_id", "manifest", "sample_cmd", "sample_query"),
    [
        ("knowledge", KNOWLEDGE_MODULE, "knowledge.remember", "knowledge.list_lessons"),
        ("learning", LEARNING_MODULE, "learning.record_activity", "learning.list_candidates"),
        ("exports", EXPORTS_MODULE, "exports.record_note_written", "exports.list_pending_notes"),
    ],
)
def test_disabling_optional_module_unregisters_and_returns_module_disabled(
    module_id: str,
    manifest: ModuleManifest,
    sample_cmd: str,
    sample_query: str,
) -> None:
    registry = _build_registry(disabled=frozenset({module_id}))

    # Core module remains registered and functional.
    assert registry.command_by_name("access.create_principal").name == "access.create_principal"

    # Subscribers of the disabled module are unregistered.
    assert not any(s.consumer_id.startswith(f"{module_id}.") for s in registry.subscribers())

    # Command and query lookups by name and DTO type raise MODULE_DISABLED.
    with pytest.raises(PreconditionFailed) as cmd_err:
        registry.command_by_name(sample_cmd)
    assert cmd_err.value.code is ErrorCode.MODULE_DISABLED

    with pytest.raises(PreconditionFailed) as qry_err:
        registry.query_by_name(sample_query)
    assert qry_err.value.code is ErrorCode.MODULE_DISABLED

    first_cmd_dto = cast("CommandSpec", manifest.commands[0]).dto
    with pytest.raises(PreconditionFailed) as dto_cmd_err:
        registry.command(first_cmd_dto)
    assert dto_cmd_err.value.code is ErrorCode.MODULE_DISABLED

    first_qry_dto = cast("QuerySpec", manifest.queries[0]).dto
    with pytest.raises(PreconditionFailed) as dto_qry_err:
        registry.query(first_qry_dto)
    assert dto_qry_err.value.code is ErrorCode.MODULE_DISABLED


def test_disabling_all_optional_modules_preserves_core() -> None:
    registry = _build_registry(disabled=frozenset({"knowledge", "learning", "exports"}))
    assert registry.disabled_modules() == frozenset({"knowledge", "learning", "exports"})
    assert registry.command_by_name("access.create_principal").name == "access.create_principal"
    for name in ("knowledge.remember", "learning.record_activity", "exports.record_note_written"):
        with pytest.raises(PreconditionFailed) as err:
            registry.command_by_name(name)
        assert err.value.code is ErrorCode.MODULE_DISABLED


def test_planner_plugins_only_accepts_six_control_plane_component_kinds() -> None:
    actual = frozenset(k.value for k in ComponentKind)
    assert actual == _EXPECTED_KINDS
    assert len(ComponentKind) == 6
    assert frozenset(ComponentKind) == CONTROL_PLANE_COMPONENT_KINDS

    def _factory(_ctx: PluginContext) -> object:
        return object()

    specs = tuple(
        ComponentSpec(kind=kind, key=f"acme.{kind.value}", side=Side.CONTROL_PLANE, factory=_factory)
        for kind in ComponentKind
    )
    manifest = PluginManifest(
        id="acme.control-plane",
        version="1.0.0",
        plugin_api=API_VERSION,
        requires_planner=">=0.1.0,<1.0",
        title="Acme Control Plane",
        publisher="Acme",
        components=specs,
    )
    validate_manifest(manifest, planner_version="0.1.0")

    for excluded in _EXCLUDED_KINDS:
        with pytest.raises(ValueError, match="is not a valid ComponentKind"):
            ComponentSpec(
                kind=excluded,  # type: ignore[arg-type]
                key=f"acme.{excluded}",
                side=Side.HOST,
                factory=_factory,
            )


def test_planner_plugins_manifest_validation_and_entry_point_group() -> None:
    def _factory(_ctx: PluginContext) -> object:
        return object()

    spec = ComponentSpec(
        kind=ComponentKind.EXPORTER,
        key="acme.markdown",
        side=Side.CONTROL_PLANE,
        factory=_factory,
    )
    bad_id = PluginManifest(
        id="invalid_id",
        version="1.0.0",
        plugin_api=API_VERSION,
        requires_planner=">=0.1.0",
        title="Bad",
        publisher="Acme",
        components=(spec,),
    )
    with pytest.raises(ValueError, match="invalid plugin id"):
        validate_manifest(bad_id)

    bad_api = PluginManifest(
        id="acme.exporter",
        version="1.0.0",
        plugin_api=999,
        requires_planner=">=0.1.0",
        title="Bad API",
        publisher="Acme",
        components=(spec,),
    )
    with pytest.raises(ValueError, match="unsupported plugin_api"):
        validate_manifest(bad_api)

    assert requires_planner_matches("0.1.0", ">=0.1.0,<0.2.0") is True
    assert requires_planner_matches("0.2.0", ">=0.1.0,<0.2.0") is False

    pyproject = pathlib.Path(__file__).resolve().parents[2] / "pyproject.toml"
    parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert "planner.plugins" in parsed["project"]["entry-points"]


def test_background_services_and_baseline_schemas_present() -> None:
    class _Clock(Clock):
        @override
        def now(self) -> datetime:
            return datetime.now(UTC)

    class _Ids(IdGenerator):
        @override
        def new_id(self) -> Any:
            raise AssertionError("not called")

    class _Bus:
        def dispatch(self, cmd: object, *, actor: object, meta: object) -> object:
            raise AssertionError("not called")

    disabled_knowledge = _build_registry(disabled=frozenset({"knowledge"}))
    with pytest.raises(PreconditionFailed) as err:
        MemoryExpirer(_Bus(), registry=disabled_knowledge, clock=_Clock(), ids=_Ids())
    assert err.value.code is ErrorCode.MODULE_DISABLED

    assert LearningRecompute.__name__ == "LearningRecompute"
    assert VaultPush.__name__ == "VaultPush"

    baseline = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql"
    ).read_text(encoding="utf-8")
    for schema in ("planner_knowledge", "planner_learning", "planner_exports"):
        assert f"CREATE SCHEMA {schema};" in baseline


def test_learning_task_outcome_signals_handles_real_execution_events_and_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from planner.kernel.events import EventEnvelope
    from planner.kernel.ids import (
        AttemptId,
        EntityId,
        EventId,
        PlanId,
        PrincipalId,
        ProjectId,
        RevisionId,
        RunId,
        ScopeId,
        TaskId,
        WorkspaceId,
    )
    from planner.modules.execution.domain.events import TaskAdvanced, TaskStalled
    from planner.modules.execution.public import (
        Attempt,
        AttemptRepository,
        AttemptState,
        CheckExecution,
        CheckExecutionRepository,
        Run,
        RunKind,
        RunRepository,
        RunStatus,
        RunTask,
        RunTaskRepository,
        TaskKind,
        TaskStatus,
    )
    from planner.modules.learning.application.subscribers import task_outcome_signals
    from planner.modules.learning.domain.activity import Outcome
    from planner.modules.learning.ports import (
        ActivityRecordRepository,
        CandidateProposalRepository,
        CandidateRepository,
        SignalRepository,
    )
    from planner.modules.workspace import public as workspace_pub

    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    ws_id = WorkspaceId(uuid4())
    proj_id = ProjectId(uuid4())
    plan_id = PlanId(uuid4())
    rev_id = RevisionId(uuid4())
    run_id = RunId(uuid4())
    task_id = TaskId(uuid4())
    attempt_id = AttemptId(uuid4())
    principal_id = PrincipalId(uuid4())
    digest = "sha256:" + "a" * 64

    run = Run(
        id=run_id,
        workspace_id=ws_id,
        project_id=proj_id,
        scope_id=ScopeId(proj_id),
        kind=RunKind.PLAN,
        status=RunStatus.RUNNING,
        plan_id=plan_id,
        revision_id=rev_id,
        spec_id="spec-1",
        spec_digest=digest,
        created_by=principal_id,
        created_at=now,
        updated_at=now,
    )
    task = RunTask(
        id=task_id,
        run_id=run_id,
        workspace_id=ws_id,
        plan_id=plan_id,
        revision_id=rev_id,
        spec_entity_id=EntityId(uuid4()),
        spec_entity_kind="item",
        display_key="I-01",
        position=1,
        kind=TaskKind.ITEM,
        status=TaskStatus.ACCEPTED,
        work_kind="code",
        profile="default",
        review_mode="none",
        review_profile=None,
        declared_write_scope=None,
        checks=("unit",),
        task_digest=digest,
        current_attempt_id=attempt_id,
        attempt_count=1,
    )
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        attempt_no=1,
        state=AttemptState.SUCCEEDED,
        started_at=now,
        finished_at=now,
    )
    check = CheckExecution(
        id=uuid4(),
        workspace_id=ws_id,
        run_id=run_id,
        task_id=task_id,
        revision_id=rev_id,
        check_spec_id=None,
        check_key="unit",
        outcome="passed",
        recorded_at=now,
    )

    recorded: list[Any] = []

    class _RunRepo:
        def get(self, rid: RunId) -> Run:
            assert rid == run_id
            return run

    class _TaskRepo:
        def get(self, tid: TaskId) -> RunTask:
            assert tid == task_id
            return task

    class _AttemptRepo:
        def get(self, aid: AttemptId) -> Attempt:
            assert aid == attempt_id
            return attempt

        def list_stages(self, aid: AttemptId) -> tuple[Any, ...]:
            return ()

        def list_stages_for_task(self, tid: TaskId) -> tuple[Any, ...]:
            return ()

    class _CheckRepo:
        def list_for_task(self, tid: TaskId) -> tuple[CheckExecution, ...]:
            return (check,)

    class _ActivityRepo:
        def exists(self, workspace_id: WorkspaceId, source_key: str) -> bool:
            return any(r.source_key == source_key for r in recorded)

        def add(self, record: Any) -> bool:
            recorded.append(record)
            return True

        def lock_project(self, project_id: ProjectId) -> None:
            pass

        def count_for_project(self, project_id: ProjectId) -> int:
            return len(recorded)

        def pathology_history(self, scope_id: Any, *, window: int, including: Any) -> dict[Any, int]:
            return {}

        def pathology_stats(self, project_id: ProjectId, *, window: int) -> dict[Any, int]:
            return {}

        def get(self, activity_id: Any) -> Any:
            return recorded[-1]

        def by_source(self, workspace_id: WorkspaceId, source_key: str) -> Any:
            return next((r.id for r in recorded if r.source_key == source_key), None)

        def history_entries(
            self, scope_id: Any, *, window: int, observed_at: datetime, activity_id: Any
        ) -> tuple[Any, ...]:
            return tuple(recorded)

        def recent_for_project(self, project_id: ProjectId, *, window: int) -> tuple[Any, ...]:
            return tuple(recorded)

    class _CandidateRepo:
        def add(self, candidate: Any) -> None:
            pass

        def by_fingerprint(self, scope_id: Any, fingerprint: str) -> Any:
            return None

        def shortlist_pool(self, scope_id: Any, *, limit: int = 2000) -> tuple[Any, ...]:
            return ()

    repos: dict[type[Any], Any] = {
        RunRepository: _RunRepo(),
        RunTaskRepository: _TaskRepo(),
        AttemptRepository: _AttemptRepo(),
        CheckExecutionRepository: _CheckRepo(),
        ActivityRecordRepository: _ActivityRepo(),
        CandidateRepository: _CandidateRepo(),
        SignalRepository: SimpleNamespace(
            add=lambda signal: True,
            count_activities_for_project=lambda pid: len(recorded),
        ),
        CandidateProposalRepository: SimpleNamespace(add=lambda proposal: None),
    }

    class _UoW:
        def repo(self, port: type[Any]) -> Any:
            return repos[port]

        def record(self, event: object) -> None:
            pass

    class _Clock:
        def now(self) -> datetime:
            return now

    class _Ids:
        def new_id(self) -> UUID:
            return uuid4()

    class _LearningConfig:
        def get(self, key: str, default: Any = None) -> Any:
            return True if key == "learning.signals.enabled" else default

        def section(self, _section_cls: type[Any]) -> Any:
            from planner.modules.learning.domain.activity import (
                ConfidenceSettings,
                ConsolidationSettings,
                DetectorSettings,
                Thresholds,
            )

            return SimpleNamespace(
                detectors=DetectorSettings(),
                confidence=ConfidenceSettings(),
                thresholds=Thresholds(),
                consolidation=ConsolidationSettings(),
            )

    class _Ctx:
        clock = _Clock()
        ids = _Ids()

        def config_for(self, scope: object) -> _LearningConfig:
            return _LearningConfig()

    monkeypatch.setattr(workspace_pub, "workspace_of_project", lambda uow, pid: ws_id)

    def _make_envelope(domain_event: TaskAdvanced | TaskStalled) -> EventEnvelope:
        return EventEnvelope(
            id=EventId(uuid4()),
            type=domain_event.event_type,
            schema_version=1,
            workspace_id=ws_id,
            stream_kind="run",
            stream_id=run_id,
            stream_seq=1,
            workspace_seq=1,
            global_position=None,
            actor_id=principal_id,
            request_id="req_test",
            correlation_id="req_test",
            causation_id=None,
            occurred_at=now,
            recorded_at=now,
            payload=domain_event.payload(),
        )

    # 1. Non-terminal TaskAdvanced (e.g. run_stage on an EXECUTING task) must be ignored.
    executing_task = RunTask(
        id=task_id,
        run_id=run_id,
        workspace_id=ws_id,
        plan_id=plan_id,
        revision_id=rev_id,
        spec_entity_id=task.spec_entity_id,
        spec_entity_kind="item",
        display_key="I-01",
        position=1,
        kind=TaskKind.ITEM,
        status=TaskStatus.EXECUTING,
        work_kind="code",
        profile="default",
        review_mode="none",
        review_profile=None,
        declared_write_scope=None,
        checks=("unit",),
        task_digest=digest,
        current_attempt_id=attempt_id,
        attempt_count=1,
    )
    repos[RunTaskRepository] = SimpleNamespace(get=lambda tid: executing_task)
    task_outcome_signals(
        _make_envelope(TaskAdvanced(run_id, ws_id, task_id, action="run_stage", advance_rule="next")),
        cast("Any", _Ctx()),
        cast("Any", _UoW()),
    )
    assert recorded == []

    # 2. Terminal TaskAdvanced(action="accept") with stage-less SUCCEEDED attempt and CheckExecution.
    repos[RunTaskRepository] = _TaskRepo()
    task_outcome_signals(
        _make_envelope(TaskAdvanced(run_id, ws_id, task_id, action="accept", advance_rule="accepted")),
        cast("Any", _Ctx()),
        cast("Any", _UoW()),
    )
    assert len(recorded) == 1
    assert recorded[0].outcome is Outcome.SUCCESS
    assert recorded[0].task_outcome is Outcome.SUCCESS

    # 3. TaskStalled with FAILED attempt and failed CheckExecution records failure outcome.
    recorded.clear()
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        attempt_no=1,
        state=AttemptState.FAILED,
        started_at=now,
        finished_at=now,
    )
    task = RunTask(
        id=task_id,
        run_id=run_id,
        workspace_id=ws_id,
        plan_id=plan_id,
        revision_id=rev_id,
        spec_entity_id=task.spec_entity_id,
        spec_entity_kind="item",
        display_key="I-01",
        position=1,
        kind=TaskKind.ITEM,
        status=TaskStatus.FAILED,
        work_kind="code",
        profile="default",
        review_mode="none",
        review_profile=None,
        declared_write_scope=None,
        checks=("unit",),
        task_digest=digest,
        current_attempt_id=attempt_id,
        attempt_count=1,
    )
    check = CheckExecution(
        id=uuid4(),
        workspace_id=ws_id,
        run_id=run_id,
        task_id=task_id,
        revision_id=rev_id,
        check_spec_id=None,
        check_key="unit",
        outcome="failed",
        recorded_at=now,
    )
    task_outcome_signals(
        _make_envelope(TaskStalled(run_id, ws_id, task_id, idle_seconds=300)),
        cast("Any", _Ctx()),
        cast("Any", _UoW()),
    )
    assert len(recorded) == 1
    assert recorded[0].outcome is Outcome.FAILURE
    assert recorded[0].task_outcome is Outcome.FAILURE


def _exports_test_harness(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any, Any, Any, list[Any]]:
    from planner.kernel.events import EventEnvelope
    from planner.kernel.ids import (
        AttemptId,
        EntityId,
        EventId,
        PlanId,
        PrincipalId,
        ProjectId,
        RevisionId,
        RunId,
        ScopeId,
        TaskId,
        WorkspaceId,
    )
    from planner.modules.execution.public import (
        Attempt,
        AttemptRepository,
        AttemptStage,
        AttemptState,
        CheckExecution,
        CheckExecutionRepository,
        DecisionRecord,
        DecisionRecordRepository,
        PlanAcceptanceRecord,
        PlanAcceptanceRepository,
        Run,
        RunKind,
        RunRepository,
        RunStatus,
        RunTask,
        RunTaskRepository,
        StageState,
        TaskKind,
        TaskStatus,
    )
    from planner.modules.exports.ports import VaultNoteRepository
    from planner.modules.planning import public as planning_pub
    from planner.modules.workspace import public as workspace_pub

    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    ws_id = WorkspaceId(uuid4())
    proj_id = ProjectId(uuid4())
    plan_id = PlanId(uuid4())
    rev_id = RevisionId(uuid4())
    run_id = RunId(uuid4())
    adhoc_run_id = RunId(uuid4())
    task_id = TaskId(uuid4())
    attempt_id = AttemptId(uuid4())
    principal_id = PrincipalId(uuid4())
    digest = "sha256:" + "b" * 64

    completed_run = Run(
        id=run_id,
        workspace_id=ws_id,
        project_id=proj_id,
        scope_id=ScopeId(proj_id),
        kind=RunKind.PLAN,
        status=RunStatus.COMPLETED,
        plan_id=plan_id,
        revision_id=rev_id,
        spec_id="spec-1",
        spec_digest=digest,
        created_by=principal_id,
        created_at=now,
        updated_at=now,
    )
    adhoc_run = Run(
        id=adhoc_run_id,
        workspace_id=ws_id,
        project_id=proj_id,
        scope_id=ScopeId(proj_id),
        kind=RunKind.ADHOC,
        status=RunStatus.COMPLETED,
        plan_id=None,
        revision_id=None,
        spec_id="adhoc-1",
        spec_digest=digest,
        created_by=principal_id,
        created_at=now,
        updated_at=now,
    )
    task = RunTask(
        id=task_id,
        run_id=run_id,
        workspace_id=ws_id,
        plan_id=plan_id,
        revision_id=rev_id,
        spec_entity_id=EntityId(uuid4()),
        spec_entity_kind="item",
        display_key="I-01",
        position=1,
        kind=TaskKind.ITEM,
        status=TaskStatus.ACCEPTED,
        work_kind="code",
        profile="default",
        review_mode="none",
        review_profile=None,
        declared_write_scope=None,
        checks=("unit",),
        task_digest=digest,
        current_attempt_id=attempt_id,
        attempt_count=2,
    )
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        attempt_no=2,
        state=AttemptState.SUCCEEDED,
        started_at=now,
        finished_at=now,
    )
    stage = AttemptStage(
        id=uuid4(),
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        stage_id="implement",
        stage_type="agent_step",
        round_no=1,
        state=StageState.SUCCEEDED,
        fencing_token=1,
        started_at=now,
        finished_at=now,
    )
    check = CheckExecution(
        id=uuid4(),
        workspace_id=ws_id,
        run_id=run_id,
        task_id=task_id,
        revision_id=rev_id,
        check_spec_id=None,
        check_key="unit",
        outcome="passed",
        recorded_at=now,
    )
    decision = DecisionRecord(
        id=uuid4(),
        run_id=run_id,
        task_id=task_id,
        expected_state_version=1,
        action="rework",
        advance_rule="rework",
        stage_id="implement",
        round_no=1,
        reason_codes=(),
        blocking_code=None,
        decided_at=now,
        decision_payload={},
        attempt_id=attempt_id,
        resulting_state_version=2,
    )
    acceptance = PlanAcceptanceRecord(
        id=uuid4(),
        workspace_id=ws_id,
        run_id=run_id,
        plan_id=plan_id,
        revision_id=rev_id,
        accepted=True,
        reasons=(),
        decided_by=principal_id,
        decided_at=now,
    )

    queued_notes: list[Any] = []
    run_map = {run_id: completed_run, adhoc_run_id: adhoc_run}

    repos: dict[type[Any], Any] = {
        RunRepository: SimpleNamespace(
            get=lambda rid: run_map[rid],
            list_active_for_project=lambda pid: (),
        ),
        RunTaskRepository: SimpleNamespace(
            list_for_run=lambda rid: (task,) if rid == run_id else (),
        ),
        CheckExecutionRepository: SimpleNamespace(
            list_for_run=lambda rid: (check,) if rid == run_id else (),
        ),
        AttemptRepository: SimpleNamespace(
            get=lambda aid: attempt,
            list_stages_for_task=lambda tid: (stage,),
        ),
        DecisionRecordRepository: SimpleNamespace(
            list_for_task=lambda tid: (decision,),
        ),
        PlanAcceptanceRepository: SimpleNamespace(
            latest_for_plan=lambda pid: acceptance if pid == plan_id else None,
        ),
        VaultNoteRepository: SimpleNamespace(
            by_event=lambda eid, kind: None,
            add=lambda note: queued_notes.append(note) or True,
        ),
    }

    class _UoW:
        def repo(self, port: type[Any]) -> Any:
            return repos[port]

        def record(self, event: object) -> None:
            pass

    plan_view = SimpleNamespace(
        plan_id=plan_id,
        project_id=proj_id,
        alias="alpha",
        title="Alpha Plan",
        lifecycle_state="active",
        current_revision_id=rev_id,
        current_revision_no=3,
    )
    rev_meta = SimpleNamespace(plan_id=plan_id, revision_no=3, digest=digest)
    spec = SimpleNamespace(
        title="Alpha Spec",
        goal="Ship it",
        phases=(SimpleNamespace(key="P-01", title="Phase 1", goal="Goal 1"),),
        items=(
            SimpleNamespace(
                key="I-01",
                phase="P-01",
                title="Task One",
                work_kind=SimpleNamespace(value="code"),
            ),
        ),
        units=(),
        requirements=(),
        decisions=(),
        checks=(),
    )
    project_view = SimpleNamespace(title="Demo Project", mounts=())

    monkeypatch.setattr(planning_pub, "get_plan_summary", lambda uow, pid: plan_view)
    monkeypatch.setattr(planning_pub, "get_revision_meta", lambda uow, rid: rev_meta)
    monkeypatch.setattr(planning_pub, "get_revision_specification", lambda uow, rid: spec)
    monkeypatch.setattr(workspace_pub, "get_project", lambda uow, pid: project_view)
    monkeypatch.setattr(workspace_pub, "workspace_of_project", lambda uow, pid: ws_id)

    uow = cast("Any", _UoW())
    event = EventEnvelope(
        id=EventId(uuid4()),
        type="urn:planner:execution:event:plan-accepted:v1",
        schema_version=1,
        workspace_id=ws_id,
        stream_kind="run",
        stream_id=run_id,
        stream_seq=1,
        workspace_seq=1,
        global_position=None,
        actor_id=principal_id,
        request_id="req_test",
        correlation_id="req_test",
        causation_id=None,
        occurred_at=now,
        recorded_at=now,
        payload={"run_id": str(run_id), "accepted": True},
    )
    return uow, (run_id, adhoc_run_id), plan_view, event, now, queued_notes


def test_exports_execution_bridge_run_report_subscriber_and_plan_markdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from planner.modules.exports.application.queries.render_plan_markdown import build_plan_view
    from planner.modules.exports.application.queries.render_run_report import build_run_view
    from planner.modules.exports.application.subscribers import run_finished_note

    uow, (run_id, adhoc_run_id), plan_view, event, now, queued_notes = _exports_test_harness(monkeypatch)

    # 1. build_run_view populates alias, revision_no, tasks, checks, steps, and rework_rounds.
    run_report = build_run_view(uow, run_id)
    assert run_report.alias == "alpha"
    assert run_report.revision_no == 3
    assert len(run_report.tasks) == 1
    assert run_report.tasks[0].key == "I-01"
    assert run_report.tasks[0].attempts == 2
    assert run_report.tasks[0].accepted_attempt_no == 2
    assert run_report.tasks[0].rework_rounds == 1
    assert len(run_report.tasks[0].checks) == 1
    assert run_report.tasks[0].checks[0].failed is False
    assert len(run_report.steps) == 1

    # 2. Ad-hoc run with revision_id=None renders without ValueError/KeyError.
    adhoc_report = build_run_view(uow, adhoc_run_id)
    assert adhoc_report.alias == "adhoc"
    assert adhoc_report.revision_no == 0

    # 3. run_finished_note with failed_only skips RunStatus.COMPLETED, and always queues it.
    class _FakeConfig:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def get(self, key: str, default: Any = None) -> Any:
            return self._data.get(key, default)

        def invalid_keys(self) -> dict[str, Any]:
            return {}

        def section(self, _cls: object) -> Any:
            return SimpleNamespace(
                notes=SimpleNamespace(
                    run_finished=self._data["exports.vault_notes.run_finished"],
                    plan_archived=True,
                )
            )

    class _NoteCtx:
        def __init__(self, mode: str) -> None:
            self._mode = mode
            self.clock = SimpleNamespace(now=lambda: now)
            self.ids = SimpleNamespace(new_id=uuid4)

        def config_for(self, scope: object) -> _FakeConfig:
            return _FakeConfig({"exports.vault_notes.run_finished": self._mode})

    run_finished_note(event, cast("Any", _NoteCtx("failed_only")), uow)
    assert queued_notes == []

    run_finished_note(event, cast("Any", _NoteCtx("always")), uow)
    assert len(queued_notes) == 1

    # 4. build_plan_view resolves completed run via PlanAcceptanceRepository and maps item status by key.
    plan_export = build_plan_view(uow, cast("Any", plan_view))
    assert plan_export.run_id == run_id
    assert plan_export.phases[0].items[0] == ("I-01", "Task One", "code", "accepted")
