"""Unit tests for planner planning compiler, agent types, lightweight extensions, and built-in resources."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import io
import json
import os
import sys
import tomllib
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar, cast
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, NotFound, PreconditionFailed, ValidationFailed
from planner.kernel.events import DomainEvent
from planner.kernel.ids import EventId, PlanId, PrincipalId, ProjectId, RevisionId, ScopeId, WorkspaceId
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import OutboxEnqueuer
from planner.modules.extensions import public as ext_public
from planner.modules.extensions.domain.pinned_registry import PinnedResource
from planner.modules.extensions.module import MODULE as EXTENSIONS_MODULE
from planner.modules.planning import public as plan_public
from planner.modules.planning.domain.agent_type import AgentType, AgentTypeId, AgentTypeSpec, AgentTypeState
from planner.modules.planning.domain.canonical import normalize_document, specification_digest
from planner.modules.planning.domain.draft import (
    Draft,
    DraftId,
    DraftState,
    mark_published,
    open_draft,
    require_current_base,
)
from planner.modules.planning.domain.draft import rebase as rebase_draft_doc
from planner.modules.planning.domain.draft import save as save_draft_doc
from planner.modules.planning.domain.plan import Plan, PlanPurpose, new_plan, record_publication
from planner.modules.planning.domain.rebase import RebaseResolution, rebase_document
from planner.modules.planning.domain.revision import RevisionMeta, RevisionOrigin, new_revision_meta
from planner.modules.planning.domain.specification import SPECIFICATION_URN, from_document
from planner.modules.planning.domain.templates import render_template
from planner.modules.planning.module import MODULE as PLANNING_MODULE
from planner.modules.planning.ports import AgentTypeRepository

T = TypeVar("T")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_AI_CORE_ROOT = os.environ.get("AI_CORE_ROOT")
_AI_CORE_ROOT = Path(_ENV_AI_CORE_ROOT) if _ENV_AI_CORE_ROOT else (_REPO_ROOT.parent / "ai-core")


class _DeterministicIdGen:
    def __init__(self, prefix: str = "test") -> None:
        self._prefix = prefix
        self._seq = 0

    def new_id(self) -> UUID:
        self._seq += 1
        return uuid5(NAMESPACE_URL, f"{self._prefix}:{self._seq}")


class _InMemoryPinnedRepo:
    def __init__(self) -> None:
        self._registry = ext_public.PinnedResourceRegistry()

    def pin(self, entry: PinnedResource) -> PinnedResource:
        return self._registry.register(entry)

    def find(
        self,
        scope_id: ScopeId,
        kind: ext_public.ResourceKind,
        key: str,
        *,
        version: ext_public.SemVer | None = None,
        digest: str | None = None,
    ) -> PinnedResource | None:
        return self._registry.resolve(scope_id, kind, key, version=version, digest=digest)

    def list_for_scope(
        self, scope_id: ScopeId, *, kind: ext_public.ResourceKind | None = None
    ) -> tuple[PinnedResource, ...]:
        return self._registry.list_for_scope(scope_id, kind=kind)


class _InMemoryAgentTypeRepo:
    def __init__(self) -> None:
        self._items: dict[AgentTypeId, AgentType] = {}

    def get(self, agent_type_id: AgentTypeId) -> AgentType:
        found = self._items.get(agent_type_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "agent type not found", details={"id": str(agent_type_id)})
        return found

    def lock(self, agent_type_id: AgentTypeId) -> AgentType:
        return self.get(agent_type_id)

    def find_by_key(self, scope_id: ScopeId, key: str) -> AgentType | None:
        for item in self._items.values():
            if item.scope_id == scope_id and item.key == key:
                return item
        return None

    def add(self, agent_type: AgentType) -> None:
        if self.find_by_key(agent_type.scope_id, agent_type.key) is not None:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "duplicate agent type key")
        self._items[agent_type.id] = agent_type

    def save(self, agent_type: AgentType, *, expected_version: int) -> None:
        current = self.get(agent_type.id)
        if current.version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "version mismatch")
        self._items[agent_type.id] = agent_type

    def list_for_scope(
        self, scope_id: ScopeId, *, state: AgentTypeState | None = None
    ) -> tuple[AgentType, ...]:
        return tuple(
            sorted(
                (
                    item
                    for item in self._items.values()
                    if item.scope_id == scope_id and (state is None or item.state is state)
                ),
                key=lambda x: (x.key, str(x.id)),
            )
        )


class _ProjectRefObj:
    def __init__(self, workspace_id: WorkspaceId, project_id: ProjectId) -> None:
        self.workspace_id = workspace_id
        self.project_id = project_id


class _NullOutbox:
    def enqueue(self, event_id: EventId, destination: str, *, available_at: datetime | None = None) -> None:
        del event_id, destination, available_at


class _TestUnitOfWork:
    def __init__(self, repos: Mapping[type, object]) -> None:
        self._repos = dict(repos)
        self.events: list[DomainEvent] = []
        self._outbox = _NullOutbox()

    @property
    def readonly(self) -> bool:
        return False

    @property
    def outbox(self) -> OutboxEnqueuer:
        return self._outbox

    def __enter__(self) -> _TestUnitOfWork:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb

    def repo[R](self, port: type[R]) -> R:
        return cast("R", self._repos[port])

    def record(self, event: DomainEvent) -> None:
        self.events.append(event)

    @contextmanager
    def savepoint(self) -> Generator[None]:
        yield

    def commit(self) -> None:
        return

    def rollback(self) -> None:
        return


def _now(offset_seconds: int = 0) -> datetime:
    return datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=offset_seconds)


def _sample_spec_doc(ids: _DeterministicIdGen, *, goal_suffix: str = "v1") -> JsonObject:
    phase_id = str(ids.new_id())
    item_id = str(ids.new_id())
    unit_a_id = str(ids.new_id())
    unit_b_id = str(ids.new_id())
    check_id = str(ids.new_id())
    crit_id = str(ids.new_id())
    mat_pinned_id = str(ids.new_id())
    mat_latest_id = str(ids.new_id())
    mat_ext_id = str(ids.new_id())
    fv_pinned = str(ids.new_id())
    fv_latest = str(ids.new_id())
    digest_b = "sha256:" + ("b" * 64)
    return {
        "schema": SPECIFICATION_URN,
        "title": "Planner Core Migration",
        "goal": f"Compile validated revision cleanly ({goal_suffix})",
        "phases": [
            {
                "id": phase_id,
                "key": "P1",
                "title": "Core implementation",
                "goal": "Implement domain module and unit verification",
                "design_state": "detailed",
            }
        ],
        "items": [
            {
                "id": item_id,
                "key": "P1.1",
                "phase": "P1",
                "title": "Implement compiler",
                "summary": "Build ExecutionSpec compiler",
                "why": "Orch requires schema-valid v1 ExecutionSpec",
                "work_kind": "code",
                "deliverables": ["ExecutionSpec compiler module"],
                "review": {
                    "mode": "required",
                    "profile": "plan-auditor",
                    "independence": "separate_session",
                    "max_rounds": 3,
                    "covers": ["P1.1"],
                    "required_evidence": ["diff", "checks"],
                },
            }
        ],
        "checks": [
            {
                "id": check_id,
                "key": "V1",
                "owner": "P1.1",
                "title": "Run pytest",
                "kind": "command",
                "category": "acceptance",
                "required": True,
                "definition": {"argv": ["pytest", "-q"], "cwd": {"mount": "repo", "path": "."}},
            }
        ],
        "units": [
            {
                "id": unit_a_id,
                "key": "P1.1/U1",
                "title": "Compiler core",
                "goal": "Implement domain compiler",
                "unit_kind": "implementation",
                "work_kind": "code",
                "mode": "delegate",
                "write_scope": [
                    {"mount": "repo", "pattern": "src/planner/modules/planning/**"},
                ],
                "checks": ["V1"],
                "instructions_md": "Write the ExecutionSpec compiler cleanly.",
            },
            {
                "id": unit_b_id,
                "key": "P1.1/U2",
                "title": "Compiler tests",
                "goal": "Verify compiler output",
                "unit_kind": "verification",
                "work_kind": "test",
                "mode": "delegate",
                "depends_on": ["P1.1/U1"],
                "write_scope": [
                    {"mount": "repo", "pattern": "tests/unit/test_planning_compiler_and_resources.py"},
                ],
                "checks": ["V1"],
                "instructions_md": "Verify invariants and schema compliance.",
            },
        ],
        "criteria": [
            {
                "id": crit_id,
                "key": "AC1",
                "owner": "P1.1",
                "statement": "Compiled ExecutionSpec validates against ai-core v1 schema",
                "verification_mode": "check",
            }
        ],
        "materials": [
            {
                "id": mat_pinned_id,
                "key": "mat-adr",
                "title": "Architecture ADR",
                "kind": "file_version",
                "file_version_id": fv_pinned,
                "role": "input",
                "freshness": {"policy": "pinned"},
                "global": True,
            },
            {
                "id": mat_latest_id,
                "key": "mat-notes",
                "title": "Live design notes",
                "kind": "file_version",
                "file_version_id": fv_latest,
                "role": "reference",
                "freshness": {"policy": "latest_at_publish"},
                "applies_to": ["P1.1"],
            },
            {
                "id": mat_ext_id,
                "key": "mat-ext",
                "title": "External reference",
                "kind": "external_source",
                "url": "https://example.invalid/design-notes",
                "retrieved_at": "2026-12-15T12:00:00Z",
                "content_digest": digest_b,
                "role": "reference",
                "freshness": {"policy": "pinned"},
                "applies_to": ["P1.1"],
            },
        ],
    }


def _validate_against_ai_core_schema(schema_name: str, payload: dict[str, Any]) -> None:
    """Validate against the real ai-core v1 JSON schema when ai_core/jsonschema is present."""
    if importlib.util.find_spec("ai_core") is not None:
        ai_core = importlib.import_module("ai_core")
        ai_core.validate_contract(schema_name, payload)
        return
    schema_dir = _AI_CORE_ROOT / "schemas" / "v1"
    if not schema_dir.is_dir() or importlib.util.find_spec("jsonschema") is None:
        return
    ai_core_python = _AI_CORE_ROOT / "python" / "src"
    if ai_core_python.is_dir():
        sys.path.insert(0, str(ai_core_python))
        if importlib.util.find_spec("ai_core") is not None:
            ai_core = importlib.import_module("ai_core")
            ai_core.validate_contract(schema_name, payload)
            return
    if importlib.util.find_spec("referencing") is not None:
        jsonschema = importlib.import_module("jsonschema")
        referencing = importlib.import_module("referencing")
        referencing_jsonschema = importlib.import_module("referencing.jsonschema")

        resources_map: list[tuple[str, Any]] = []
        for path in sorted(schema_dir.glob("*.schema.json")):
            schema_doc = json.loads(path.read_text(encoding="utf-8"))
            uri = schema_doc.get("$id", path.name)
            resources_map.append(
                (
                    uri,
                    referencing.Resource.from_contents(
                        schema_doc, default_specification=referencing_jsonschema.DRAFT202012
                    ),
                )
            )
        reg = referencing.Registry().with_resources(resources_map)
        target = json.loads((schema_dir / schema_name).read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(target, registry=reg)
        validator.validate(payload)


def test_draft_pinning_conflicts_rebase_and_immutable_revision() -> None:
    ids = _DeterministicIdGen("draft-lifecycle")
    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    plan_id = PlanId(ids.new_id())

    plan: Plan = new_plan(
        plan_id,
        _ProjectRefObj(ws_id, proj_id),
        "split-c03",
        "Planner core",
        actor,
        _now(),
        purpose=PlanPurpose.STANDARD,
    )
    schemas = plan_public.load_planning_schemas()
    base_doc = _sample_spec_doc(ids, goal_suffix="rev1")
    schemas.require_valid(SPECIFICATION_URN, base_doc)
    norm_base = normalize_document(base_doc)
    base_digest = specification_digest(norm_base)

    rev1_id = RevisionId(ids.new_id())
    rev1_meta = new_revision_meta(
        rev1_id,
        plan,
        content_digest=base_digest,
        origin=RevisionOrigin.DRAFT,
        restored_from=None,
        change_reason="initial revision",
        actor=actor,
        now=_now(10),
    )
    plan_rev1 = record_publication(plan, rev1_id, "Planner core", _now(10))

    # Verify source/material pinning metadata survived normalization
    materials = cast("list[dict[str, Any]]", norm_base["materials"])
    assert materials[0]["freshness"] == {"policy": "pinned"}
    assert materials[1]["freshness"] == {"policy": "latest_at_publish"}

    # Open two concurrent drafts based on rev1
    draft_a: Draft = open_draft(
        DraftId(ids.new_id()),
        plan_rev1,
        rev1_id,
        copy.deepcopy(norm_base),
        actor,
        _now(20),
    )
    draft_b: Draft = open_draft(
        DraftId(ids.new_id()),
        plan_rev1,
        rev1_id,
        copy.deepcopy(norm_base),
        actor,
        _now(21),
    )

    # Optimistic edit_version conflict check
    with pytest.raises(Conflict) as stale_edit:
        save_draft_doc(draft_a, copy.deepcopy(norm_base), 99, actor, _now(25))
    assert stale_edit.value.code is ErrorCode.VERSION_CONFLICT

    # Save edits on draft_a (goal updated) and publish rev2
    doc_a = copy.deepcopy(norm_base)
    doc_a["goal"] = "Compile validated revision cleanly (rev2-goal)"
    draft_a = save_draft_doc(draft_a, doc_a, 1, actor, _now(30))
    rev2_id = RevisionId(ids.new_id())
    plan_rev2 = record_publication(plan_rev1, rev2_id, "Planner core", _now(35))
    published_a = mark_published(draft_a, rev2_id, _now(35), actor=actor)
    assert published_a.state is DraftState.PUBLISHED

    # Published draft refuses further mutation (immutable lifecycle)
    with pytest.raises(PreconditionFailed) as closed_err:
        save_draft_doc(published_a, doc_a, published_a.edit_version, actor, _now(36))
    assert closed_err.value.code is ErrorCode.DRAFT_NOT_OPEN

    # draft_b still pins rev1 -> base revision conflict against plan_rev2
    with pytest.raises(Conflict) as base_err:
        require_current_base(draft_b, plan_rev2)
    assert base_err.value.code is ErrorCode.BASE_REVISION_CHANGED

    # Clean 3-way rebase when draft_b changes an independent field (title)
    validator = schemas.validator(SPECIFICATION_URN)
    doc_b_clean = copy.deepcopy(norm_base)
    doc_b_clean["title"] = "Planner Core Migration (rebased title)"
    clean_merge = rebase_document(norm_base, doc_b_clean, doc_a, (), schema=validator)
    assert clean_merge.document is not None
    assert not clean_merge.conflicts
    assert clean_merge.document["title"] == "Planner Core Migration (rebased title)"
    assert clean_merge.document["goal"] == "Compile validated revision cleanly (rev2-goal)"

    rebased_draft = rebase_draft_doc(
        draft_b,
        clean_merge.document,
        rev2_id,
        1,
        actor,
        _now(40),
    )
    assert rebased_draft.base_revision_id == rev2_id
    assert rebased_draft.edit_version == 2

    # Conflicting 3-way rebase on same field ("goal") produces structured conflicts, resolvable with theirs
    doc_b_conflict = copy.deepcopy(norm_base)
    doc_b_conflict["goal"] = "Conflicting draft_b goal"
    conflicted = rebase_document(norm_base, doc_b_conflict, doc_a, (), schema=validator)
    assert conflicted.document is None
    assert len(conflicted.conflicts) == 1
    c_id = conflicted.conflicts[0].conflict_id
    resolved = rebase_document(
        norm_base,
        doc_b_conflict,
        doc_a,
        (RebaseResolution(conflict_id=c_id, keep="theirs", new_key=None),),
        schema=validator,
    )
    assert resolved.document is not None
    assert not resolved.conflicts
    assert resolved.document["goal"] == "Compile validated revision cleanly (rev2-goal)"
    assert rev1_meta.revision_no == 1


def test_execution_spec_compiler_preserves_scope_materials_checks_review_and_validates_schema() -> None:
    ids = _DeterministicIdGen("compiler")
    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    plan_id = PlanId(ids.new_id())

    plan = new_plan(
        plan_id,
        _ProjectRefObj(ws_id, proj_id),
        "compiler-plan",
        "Compiler verification",
        actor,
        _now(),
        purpose=PlanPurpose.STANDARD,
    )
    raw_doc = _sample_spec_doc(ids)
    schemas = plan_public.load_planning_schemas()
    schemas.require_valid(SPECIFICATION_URN, raw_doc)
    norm_doc = normalize_document(raw_doc)
    spec, _findings = from_document(norm_doc)
    meta: RevisionMeta = new_revision_meta(
        RevisionId(ids.new_id()),
        plan,
        content_digest=specification_digest(norm_doc),
        origin=RevisionOrigin.DRAFT,
        restored_from=None,
        change_reason="compile test",
        actor=actor,
        now=_now(5),
    )

    compiled = plan_public.compile_revision_to_execution_spec(spec, meta)
    compiled_again = plan_public.compile_revision_to_execution_spec(spec, meta)
    assert compiled.spec_digest == compiled_again.spec_digest
    assert compiled.mode == "plan_compiled"
    assert compiled.origin.source == "planner_revision"
    assert compiled.origin.ref_id == str(meta.id)
    assert compiled.origin.revision_digest == meta.content_digest

    # All tasks, dependencies, write scopes, checks, and review requirements preserved
    by_key = {task.task_key: task for task in compiled.tasks}
    assert "P1.1/U1" in by_key
    assert "P1.1/U2" in by_key
    assert "P1.1#gate" in by_key
    assert "P1#gate" in by_key

    domain_task = by_key["P1.1/U1"]
    tests_task = by_key["P1.1/U2"]
    item_gate = by_key["P1.1#gate"]

    assert domain_task.write_scope == ("src/planner/modules/planning/**",)
    assert domain_task.checks == ("P1.1:V1",)
    assert "P1.1/U1" in tests_task.depends_on
    assert tests_task.write_scope == ("tests/unit/test_planning_compiler_and_resources.py",)
    assert tests_task.checks == ("P1.1:V1",)

    assert item_gate.review_required is True
    assert item_gate.profile == "plan-auditor"
    assert {"P1.1/U1", "P1.1/U2"}.issubset(set(item_gate.depends_on))
    assert any(step.kind == "agent_review" for step in (item_gate.steps or ()))
    assert any(cond.kind == "review_approved" for cond in (compiled.completion_conditions or ()))

    # All declared materials preserved with valid sha256 digests
    assert len(compiled.materials) == 3
    assert ("sha256:" + ("b" * 64)) in {mat.digest for mat in compiled.materials}

    # Validate against offline checks and real ai-core v1 schema
    plan_public.validate_execution_spec(compiled)
    _validate_against_ai_core_schema("execution_spec.schema.json", compiled.to_dict())

    # Cycle detection prevents compiling invalid cyclic specifications
    cyclic_doc = copy.deepcopy(norm_doc)
    cast("list[dict[str, Any]]", cyclic_doc["units"])[0]["depends_on"] = ["P1.1/U2"]
    cyclic_spec, _cyc_findings = from_document(cyclic_doc)
    with pytest.raises(ValidationFailed) as cyc_err:
        plan_public.compile_revision_to_execution_spec(cyclic_spec, meta)
    assert cyc_err.value.code is ErrorCode.DEPENDENCY_CYCLE


def test_agent_type_registry_editor_and_immutable_export_security() -> None:
    ids = _DeterministicIdGen("agent-types")
    scope_id = ScopeId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    repo = _InMemoryAgentTypeRepo()
    uow = _TestUnitOfWork({AgentTypeRepository: repo})

    spec_v1 = AgentTypeSpec(
        role="executor",
        title="Restricted Code Executor",
        description="Executes planned code tasks inside workspace write scope.",
        result_schema="urn:planner:execution:role-result:executor:v1",
        model_class="implementation",
        effort="high",
        required_capabilities=("files_read", "files_write"),
        optional_capabilities=("shell",),
        isolation_profile="worktree",
        policy_profile="workspace-write",
        permission_layer={"write_scope_only": True, "network": "disabled"},
        prompt={"system": ("plan-auditor",), "skills": ("to-tickets",)},
        context={"inherit_user_global": False, "repo_instructions": "full"},
        limits={"timeout_seconds": 1200, "idle_timeout_seconds": 180, "max_result_retries": 2},
    )
    created = plan_public.create_agent_type_entry(
        uow,
        scope_id=scope_id,
        key="custom-executor",
        spec=spec_v1,
        actor=actor,
        now=_now(),
        ids=ids,
    )
    assert created.version == 1
    assert created.state is AgentTypeState.ACTIVE

    # Optimistic version CAS mismatch is rejected
    spec_v2 = AgentTypeSpec(
        role="executor",
        title="Restricted Code Executor v2",
        description="Updated effort and timeout.",
        effort="medium",
        limits={"timeout_seconds": 900, "idle_timeout_seconds": 120, "max_result_retries": 1},
    )
    with pytest.raises(Conflict) as ver_err:
        plan_public.update_agent_type_entry(
            uow,
            agent_type_id=created.id,
            spec=spec_v2,
            expected_version=99,
            actor=actor,
            now=_now(5),
        )
    assert ver_err.value.code is ErrorCode.VERSION_CONFLICT

    updated = plan_public.update_agent_type_entry(
        uow,
        agent_type_id=created.id,
        spec=spec_v2,
        expected_version=1,
        actor=actor,
        now=_now(6),
    )
    assert updated.version == 2
    assert len(plan_public.list_agent_types_for_scope(uow, scope_id)) == 1

    # Export immutable data profile for orch
    exported = plan_public.export_agent_type_profile(uow, updated.id)
    assert exported.inherit_user_global is False
    assert exported.host_policy_bypass is False
    assert exported.permissions["policy_profile"] == "workspace-write"
    assert exported.context["inherit_user_global"] is False
    ref = exported.to_resource_ref()
    assert ref["kind"] == "profile"
    assert ref["digest"] == exported.profile_digest
    _validate_against_ai_core_schema("digest.schema.json", ref)

    # Exported profile is deeply immutable (cannot mutate nested mappings or attributes)
    with pytest.raises(FrozenInstanceError):
        cast("Any", exported).role = "admin"
    with pytest.raises(TypeError):
        cast("dict[str, object]", exported.permissions)["policy_profile"] = "trusted-full-access"
    with pytest.raises(TypeError):
        cast("dict[str, object]", exported.context)["inherit_user_global"] = True

    # Negative security checks: tokens, secrets, inherit_user_global=True, and host policy bypass rejected
    with pytest.raises(Forbidden) as sec_err:
        plan_public.create_agent_type_entry(
            uow,
            scope_id=scope_id,
            key="leaky-agent",
            spec=AgentTypeSpec(
                role="executor",
                title="Leaky Agent",
                description="Uses sk-proj-1234567890abcdef token",
            ),
            actor=actor,
            now=_now(10),
            ids=ids,
        )
    assert sec_err.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(Forbidden) as secret_key_err:
        plan_public.create_agent_type_entry(
            uow,
            scope_id=scope_id,
            key="secret-layer-agent",
            spec=AgentTypeSpec(
                role="executor",
                title="Secret Layer Agent",
                description="No raw string token here",
                permission_layer={"api_key": "placeholder"},
            ),
            actor=actor,
            now=_now(11),
            ids=ids,
        )
    assert secret_key_err.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(ValidationFailed) as bypass_err:
        plan_public.create_agent_type_entry(
            uow,
            scope_id=scope_id,
            key="bypass-agent",
            spec=AgentTypeSpec(
                role="executor",
                title="Bypass Agent",
                description="Tries full access",
                policy_profile="trusted-full-access",
            ),
            actor=actor,
            now=_now(12),
            ids=ids,
        )
    assert bypass_err.value.code is ErrorCode.EXTENSION_WIDENS_PERMISSIONS

    with pytest.raises(ValidationFailed) as inherit_err:
        plan_public.create_agent_type_entry(
            uow,
            scope_id=scope_id,
            key="inherit-global-agent",
            spec=AgentTypeSpec(
                role="executor",
                title="Inherit Agent",
                description="Tries inheriting global client config",
                context={"inherit_user_global": True},
            ),
            actor=actor,
            now=_now(13),
            ids=ids,
        )
    assert inherit_err.value.code is ErrorCode.EXTENSION_WIDENS_PERMISSIONS

    with pytest.raises(ValidationFailed) as ceiling_err:
        plan_public.export_agent_profile(
            updated,
            host_policy_ceiling={"max_timeout_seconds": 300},
        )
    assert ceiling_err.value.code is ErrorCode.EXTENSION_WIDENS_PERMISSIONS


def test_extensions_lightweight_pinned_registry_and_conflict() -> None:
    ids = _DeterministicIdGen("pinned-ext")
    scope_id = ScopeId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    repo = _InMemoryPinnedRepo()
    uow = _TestUnitOfWork({ext_public.PinnedResourceRepository: repo})

    digest_1 = "sha256:" + ("1" * 64)
    digest_2 = "sha256:" + ("2" * 64)
    pinned = ext_public.pin_resource(
        uow,
        scope_id=scope_id,
        kind=ext_public.ResourceKind.SKILL,
        key="grill-me",
        version="2.1.0",
        digest=digest_1,
        manifest={"key": "grill-me", "version": "2.1.0"},
        pinned_by=actor,
        pinned_at=_now(),
    )
    resolved = ext_public.resolve_pinned_resource(
        uow,
        scope_id=scope_id,
        kind=ext_public.ResourceKind.SKILL,
        key="grill-me",
        version="2.1.0",
        digest=digest_1,
    )
    assert resolved.id == pinned.id
    assert len(ext_public.list_pinned_resources(uow, scope_id=scope_id)) == 1

    # Idempotent re-pin with matching digest returns the same entry
    same_pin = ext_public.pin_resource(
        uow,
        scope_id=scope_id,
        kind=ext_public.ResourceKind.SKILL,
        key="grill-me",
        version="2.1.0",
        digest=digest_1,
        manifest={"key": "grill-me", "version": "2.1.0"},
        pinned_by=actor,
        pinned_at=_now(1),
    )
    assert same_pin.id == pinned.id

    # Digest conflict on same (scope_id, kind, key, version) is rejected
    with pytest.raises(Conflict) as digest_err:
        ext_public.pin_resource(
            uow,
            scope_id=scope_id,
            kind=ext_public.ResourceKind.SKILL,
            key="grill-me",
            version="2.1.0",
            digest=digest_2,
            manifest={"key": "grill-me", "version": "2.1.0"},
            pinned_by=actor,
            pinned_at=_now(2),
        )
    assert digest_err.value.code is ErrorCode.EXTENSION_DIGEST_CONFLICT


def test_builtin_planner_resources_and_skills_bundle_without_skills_package(tmp_path: Path) -> None:
    # Ensure zero dependency on academici/skills
    assert "skills" not in sys.modules
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = [str(d).lower() for d in pyproject["project"]["dependencies"]]
    assert not any("skills" in d for d in deps)
    assert "src/planner/resources/**" in pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["artifacts"]
    assert "skills" not in EXTENSIONS_MODULE.depends_on
    assert EXTENSIONS_MODULE.depends_on == ("access", "workspace")
    assert PLANNING_MODULE.depends_on == ("access", "workspace", "artifacts", "extensions")

    builtins = ext_public.load_builtin_resources()
    assert tuple(sorted(builtins.skills)) == ("grill-me", "research", "to-spec", "to-tickets")
    assert tuple(sorted(builtins.plan_templates)) == ("bugfix", "feature")
    assert tuple(sorted(builtins.agent_profiles)) == ("plan-auditor", "registrar")
    assert tuple(sorted(builtins.workflows)) == ("plan-audit", "reviewed-development")

    # Templates render offline without skills and validate cleanly against SPECIFICATION_URN
    ids = _DeterministicIdGen("builtin-render")
    schemas = plan_public.load_planning_schemas()
    for tmpl_key in ("feature", "bugfix"):
        tmpl = builtins.plan_template(tmpl_key)
        rendered = render_template(
            tmpl.template_json,
            {"title": f"Test {tmpl_key}", "goal": f"Verify offline {tmpl_key} rendering"},
            tmpl.inputs_schema,
            f"Test {tmpl_key}",
            ids,
            {"key": tmpl_key, "version": str(tmpl.version), "digest": tmpl.digest},
        )
        schemas.require_valid(SPECIFICATION_URN, rendered)
        spec, _tmpl_findings = from_document(normalize_document(rendered))
        assert spec.title == f"Test {tmpl_key}"

    # Deterministic planner-skills-bundle generation + verification
    bundle_1 = ext_public.build_planner_skills_bundle(tmp_path / "b1", bundle_version="0.1.0")
    bundle_2 = ext_public.build_planner_skills_bundle(tmp_path / "b2", bundle_version="0.1.0")
    assert bundle_1.archive_bytes == bundle_2.archive_bytes
    assert bundle_1.manifest == bundle_2.manifest
    assert bundle_1.manifest.bundle_id == "planner-skills-bundle"
    assert [s.key for s in bundle_1.manifest.skills] == ["grill-me", "research", "to-spec", "to-tickets"]
    assert bundle_1.archive_path is not None
    assert bundle_1.archive_path.is_file()
    assert bundle_1.manifest_path is not None
    assert bundle_1.manifest_path.is_file()

    verified = ext_public.verify_planner_skills_bundle(bundle_1.archive_bytes, bundle_1.manifest)
    assert verified == bundle_1.manifest
    _validate_against_ai_core_schema("skill_bundle_manifest.schema.json", bundle_1.manifest.to_dict())

    # Tampered archive fails digest verification
    with pytest.raises(Conflict) as tamper_err:
        ext_public.verify_planner_skills_bundle(bundle_1.archive_bytes + b"tamper", bundle_1.manifest)
    assert tamper_err.value.code is ErrorCode.EXTENSION_DIGEST_CONFLICT

    # Tampered archive bytes inside valid manifest wrapper fails per-skill digest verification
    import gzip
    import tarfile

    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        for skill_key in ("grill-me", "research", "to-spec", "to-tickets"):
            content = b"tampered skill\n" if skill_key == "grill-me" else b"# ok\n"
            info = tarfile.TarInfo(name=f"skills/{skill_key}/SKILL.md")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    bad_archive = buf.getvalue()
    bad_manifest = bundle_1.manifest.to_dict()
    from planner.modules.extensions.domain.digest_rules import file_digest

    bad_manifest["archive_digest"] = file_digest(bad_archive)
    with pytest.raises(Conflict) as skill_tamper_err:
        ext_public.verify_planner_skills_bundle(bad_archive, bad_manifest)
    assert skill_tamper_err.value.code is ErrorCode.EXTENSION_DIGEST_CONFLICT


def test_execution_spec_compiler_preserves_custom_review_profile_on_unit_and_unitless_items() -> None:
    ids = _DeterministicIdGen("compiler-review-profile")
    ws_id = WorkspaceId(ids.new_id())
    proj_id = ProjectId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    plan = new_plan(
        PlanId(ids.new_id()),
        _ProjectRefObj(ws_id, proj_id),
        "review-profile-plan",
        "Review profile preservation",
        actor,
        _now(),
        purpose=PlanPurpose.STANDARD,
    )
    doc = _sample_spec_doc(ids)
    cast("list[dict[str, Any]]", doc["items"]).append(
        {
            "id": str(ids.new_id()),
            "key": "P1.2",
            "phase": "P1",
            "title": "Harden policy boundary",
            "summary": "Unitless item with dedicated security reviewer",
            "why": "Keep execute on executor profile and agent_review on security-reviewer",
            "work_kind": "code",
            "deliverables": ["Hardened policy checks"],
            "change_hints": [{"mount": "repo", "pattern": "src/planner/security/**", "change": "modify"}],
            "review": {
                "mode": "required",
                "profile": "security-reviewer",
                "independence": "separate_runtime",
                "max_rounds": 4,
                "covers": ["P1.2"],
                "required_evidence": ["diff"],
            },
        }
    )
    schemas = plan_public.load_planning_schemas()
    schemas.require_valid(SPECIFICATION_URN, doc)
    norm_doc = normalize_document(doc)
    spec, _findings = from_document(norm_doc)
    meta = new_revision_meta(
        RevisionId(ids.new_id()),
        plan,
        content_digest=specification_digest(norm_doc),
        origin=RevisionOrigin.DRAFT,
        restored_from=None,
        change_reason="verify per-task review profiles",
        actor=actor,
        now=_now(10),
    )

    compiled = plan_public.compile_revision_to_execution_spec(spec, meta)
    by_key = {task.task_key: task for task in compiled.tasks}

    # Unit-bearing item: P1.1#gate and its agent_review step both keep 'plan-auditor'
    item_gate = by_key["P1.1#gate"]
    gate_steps = {step.step_id: step for step in (item_gate.steps or ())}
    assert item_gate.profile == "plan-auditor"
    assert gate_steps["agent-review"].kind == "agent_review"
    assert gate_steps["agent-review"].profile == "plan-auditor"

    # Unit-less item: task/execute stay on 'executor', while agent_review uses 'security-reviewer'
    unitless = by_key["P1.2"]
    unitless_steps = {step.step_id: step for step in (unitless.steps or ())}
    assert unitless.profile == "executor"
    assert unitless.write_scope == ("src/planner/security/**",)
    assert unitless.review_required is True
    assert unitless_steps["execute"].kind == "agent_step"
    assert unitless_steps["execute"].profile == "executor"
    assert unitless_steps["agent-review"].kind == "agent_review"
    assert unitless_steps["agent-review"].profile == "security-reviewer"
    assert compiled.limits.max_review_rounds == 4
    _validate_against_ai_core_schema("execution_spec.schema.json", compiled.to_dict())


def test_agent_type_validation_blocks_capabilities_compound_secrets_truthy_bypass_and_nested_profiles() -> (
    None
):
    ids = _DeterministicIdGen("agent-type-hardening")
    scope_id = ScopeId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    repo = _InMemoryAgentTypeRepo()
    uow = _TestUnitOfWork({AgentTypeRepository: repo})

    # Legitimate plural token budget and explicit False bypass flags remain valid
    valid = plan_public.create_agent_type_entry(
        uow,
        scope_id=scope_id,
        key="hardened-reviewer",
        spec=AgentTypeSpec(
            role="advisor",
            title="Hardened Reviewer",
            description="Validates budgets without leaking secrets.",
            permission_layer={"tools": {"allow": ["fs.read"]}, "bypass_host_policy": False},
            context={"inherit_user_global": False, "skills_budget_tokens": 6000},
        ),
        actor=actor,
        now=_now(),
        ids=ids,
    )
    exported = plan_public.export_agent_profile(valid)
    assert exported.host_policy_bypass is False

    # 1 & 2: Secret patterns inside required_capabilities / optional_capabilities
    for idx, spec in enumerate(
        (
            AgentTypeSpec(
                role="executor",
                title="Cap Leak 1",
                description="Token in required_capabilities",
                required_capabilities=("sk-proj-1234567890abcdef",),
            ),
            AgentTypeSpec(
                role="executor",
                title="Cap Leak 2",
                description="Secret URI in optional_capabilities",
                optional_capabilities=("secret://vault/prod/api-token",),
            ),
        )
    ):
        with pytest.raises(Forbidden) as cap_err:
            plan_public.create_agent_type_entry(
                uow,
                scope_id=scope_id,
                key=f"bad-cap-{idx}",
                spec=spec,
                actor=actor,
                now=_now(idx + 1),
                ids=ids,
            )
        assert cap_err.value.code is ErrorCode.FORBIDDEN

    # 3: Compound secret keys in permission_layer / context (snake, kebab, camelCase)
    for idx, layer in enumerate(
        (
            {"github_token": "plain-placeholder"},
            {"openai_api_key": "plain-placeholder"},
            {"x-api-key": "plain-placeholder"},
            {"db_password": "plain-placeholder"},
            {"githubToken": "plain-placeholder"},
        )
    ):
        with pytest.raises(Forbidden) as key_err:
            plan_public.create_agent_type_entry(
                uow,
                scope_id=scope_id,
                key=f"bad-secret-key-{idx}",
                spec=AgentTypeSpec(
                    role="executor",
                    title="Compound Secret Key",
                    description="Attempts compound secret key",
                    permission_layer=layer,
                ),
                actor=actor,
                now=_now(10 + idx),
                ids=ids,
            )
        assert key_err.value.code is ErrorCode.FORBIDDEN

    # 4 & 5: Non-False/non-None values on HOST_BYPASS_KEYS (string "true", int 1, int 0, string "false")
    for idx, layer in enumerate(
        (
            {"bypass_host_policy": "true"},
            {"bypass_host_policy": 1},
            {"bypass_host_policy": 0},
            {"bypass-host-policy": "false"},
        )
    ):
        with pytest.raises(ValidationFailed) as bypass_val_err:
            plan_public.create_agent_type_entry(
                uow,
                scope_id=scope_id,
                key=f"bad-bypass-val-{idx}",
                spec=AgentTypeSpec(
                    role="executor",
                    title="Truthy Bypass",
                    description="Attempts non-boolean bypass value",
                    permission_layer=layer,
                ),
                actor=actor,
                now=_now(20 + idx),
                ids=ids,
            )
        assert bypass_val_err.value.code is ErrorCode.EXTENSION_WIDENS_PERMISSIONS

    # 6: Nested policy_profile / isolation_profile overrides inside permission_layer or context
    nested_cases: tuple[tuple[JsonObject, JsonObject], ...] = (
        ({"policy_profile": "trusted-full-access"}, {"inherit_user_global": False}),
        ({"nested": {"policy_profile": "unconfined"}}, {"inherit_user_global": False}),
        ({}, {"inherit_user_global": False, "isolation_profile": "privileged"}),
    )
    for idx, (layer, ctx) in enumerate(nested_cases):
        with pytest.raises(ValidationFailed) as nested_err:
            plan_public.create_agent_type_entry(
                uow,
                scope_id=scope_id,
                key=f"bad-nested-profile-{idx}",
                spec=AgentTypeSpec(
                    role="executor",
                    title="Nested Profile Override",
                    description="Attempts forbidden nested profile override",
                    permission_layer=layer,
                    context=ctx,
                ),
                actor=actor,
                now=_now(30 + idx),
                ids=ids,
            )
        assert nested_err.value.code is ErrorCode.EXTENSION_WIDENS_PERMISSIONS


def test_extensions_resolve_resource_resolves_all_builtins_with_empty_pack_repos() -> None:
    class _EmptyPackRepo:
        def list_versions(self) -> tuple[Any, ...]:
            return ()

    class _EmptyResourceRepo:
        def versions_of(self, kind: Any, key: str, pack_version_ids: Any) -> tuple[Any, ...]:
            del kind, key, pack_version_ids
            return ()

        def list_in_pack_versions(self, pack_version_ids: Any, *, kind: Any = None) -> tuple[Any, ...]:
            del pack_version_ids, kind
            return ()

    class _EmptyQuarantineRepo:
        def quarantined_ids(self, version_ids: Any) -> frozenset[Any]:
            del version_ids
            return frozenset()

    from planner.modules.extensions.ports import QuarantineRepository

    class _DefaultExtConfig:
        def __init__(self) -> None:
            self._values: dict[str, Any] = {
                "extensions.packs.priority": {},
                "extensions.packs.enabled": [],
                "extensions.packs.versions": {},
                "extensions.resources.pinned": {},
                "extensions.role_profiles": {},
            }

        def get(self, key: str) -> Any:
            return self._values[key]

    uow = _TestUnitOfWork(
        {
            ext_public.PackRepository: _EmptyPackRepo(),
            ext_public.ResourceRepository: _EmptyResourceRepo(),
            QuarantineRepository: _EmptyQuarantineRepo(),
        }
    )
    cfg = cast("Any", _DefaultExtConfig())

    for skill_key in ext_public.BUILTIN_SKILL_KEYS:
        view = ext_public.resolve_resource(uow, ext_public.ResourceKind.SKILL, skill_key, config=cfg)
        assert view.key == skill_key
        loaded = ext_public.get_resource_version(
            uow, cast("Any", view.resource_version_id), include_bodies=True
        )
        assert loaded.bodies is not None
        assert "SKILL.md" in loaded.bodies

    for tmpl_key in ext_public.BUILTIN_PLAN_TEMPLATE_KEYS:
        view = ext_public.resolve_resource(uow, ext_public.ResourceKind.PLAN_TEMPLATE, tmpl_key, config=cfg)
        assert view.key == tmpl_key
        loaded = ext_public.get_resource_version(
            uow, cast("Any", view.resource_version_id), include_bodies=True
        )
        assert loaded.bodies is not None
        assert "template.json" in loaded.bodies

    for prof_key in ext_public.BUILTIN_AGENT_PROFILE_KEYS:
        view = ext_public.resolve_resource(uow, ext_public.ResourceKind.AGENT_PROFILE, prof_key, config=cfg)
        assert view.key == prof_key

    for wf_key in ext_public.BUILTIN_WORKFLOW_KEYS:
        view = ext_public.resolve_resource(uow, ext_public.ResourceKind.WORKFLOW, wf_key, config=cfg)
        assert view.key == wf_key

    with pytest.raises(NotFound):
        ext_public.resolve_resource(uow, ext_public.ResourceKind.SKILL, "unknown-skill", config=cfg)


def test_postgres_agent_type_repository_serializes_nested_frozen_mappings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if importlib.util.find_spec("psycopg") is None:
        from types import ModuleType

        class _StubJsonb:
            def __init__(self, obj: object, dumps: Any = json.dumps) -> None:
                self.obj = obj
                self.dumps = dumps

        psycopg_mod = ModuleType("psycopg")
        psycopg_types = ModuleType("psycopg.types")
        psycopg_types_json = ModuleType("psycopg.types.json")
        psycopg_errors = ModuleType("psycopg.errors")
        psycopg_pool = ModuleType("psycopg_pool")

        cast("Any", psycopg_mod).Connection = object
        cast("Any", psycopg_mod).Cursor = object
        cast("Any", psycopg_mod).Error = Exception
        cast("Any", psycopg_mod).OperationalError = Exception
        cast("Any", psycopg_types_json).Jsonb = _StubJsonb
        cast("Any", psycopg_types).json = psycopg_types_json
        cast("Any", psycopg_errors).Diagnostic = object
        cast("Any", psycopg_mod).types = psycopg_types
        cast("Any", psycopg_mod).errors = psycopg_errors
        cast("Any", psycopg_pool).PoolTimeout = Exception

        for name, mod in (
            ("psycopg", psycopg_mod),
            ("psycopg.types", psycopg_types),
            ("psycopg.types.json", psycopg_types_json),
            ("psycopg.errors", psycopg_errors),
            ("psycopg_pool", psycopg_pool),
        ):
            monkeypatch.setitem(sys.modules, name, mod)
        for stale in list(sys.modules):
            if stale.startswith("planner.adapters.postgres"):
                monkeypatch.delitem(sys.modules, stale, raising=False)

    from planner.adapters.postgres.planning.agent_types import PostgresAgentTypeRepository
    from planner.modules.planning.domain.agent_type import create_agent_type, update_agent_type

    class _FakeCursor:
        def __init__(self, row: tuple[Any, ...] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._row

    class _FakeConn:
        def __init__(self) -> None:
            self.recorded_dumps: list[str] = []

        def execute(self, query: str, params: tuple[Any, ...]) -> _FakeCursor:
            del query
            for param in params:
                dumps_fn = getattr(param, "dumps", None)
                if callable(dumps_fn):
                    self.recorded_dumps.append(str(dumps_fn(param.obj)))
            return _FakeCursor((params[-2],))

    ids = _DeterministicIdGen("pg-agent-type")
    scope_id = ScopeId(ids.new_id())
    actor = PrincipalId(ids.new_id())
    spec = AgentTypeSpec(
        role="advisor",
        title="Plan Auditor",
        description="Nested permission_layer and context budgets",
        permission_layer={"tools": {"allow": ["fs.read"]}},
        context={"inherit_user_global": False, "budgets": {"supporting": 0}},
        prompt={"role_contract": ("advisor/role", "advisor/plan_auditor")},
    )
    created = create_agent_type(
        AgentTypeId(ids.new_id()),
        scope_id,
        "plan-auditor",
        spec,
        actor=actor,
        now=_now(),
    )
    updated = update_agent_type(
        created,
        spec,
        expected_version=1,
        actor=actor,
        now=_now(5),
    )

    conn = _FakeConn()
    pg_repo = PostgresAgentTypeRepository(cast("Any", conn))
    pg_repo.add(created)
    pg_repo.save(updated, expected_version=1)

    assert any('"allow":["fs.read"]' in dumped for dumped in conn.recorded_dumps)
    assert any('"supporting":0' in dumped for dumped in conn.recorded_dumps)


def test_skill_bundle_manifest_rejects_empty_skills_and_unsafe_paths(tmp_path: Path) -> None:
    bundle = ext_public.build_planner_skills_bundle(tmp_path / "b", bundle_version="0.1.0")
    empty_skills = bundle.manifest.to_dict()
    empty_skills["skills"] = []
    with pytest.raises(ValidationFailed) as empty_err:
        ext_public.verify_planner_skills_bundle(bundle.archive_bytes, empty_skills)
    assert empty_err.value.code is ErrorCode.SCHEMA_INVALID

    unsafe_path = bundle.manifest.to_dict()
    unsafe_path["skills"][0]["path"] = "../escape/SKILL.md"
    with pytest.raises(ValidationFailed) as path_err:
        ext_public.verify_planner_skills_bundle(bundle.archive_bytes, unsafe_path)
    assert path_err.value.code is ErrorCode.SCHEMA_INVALID
