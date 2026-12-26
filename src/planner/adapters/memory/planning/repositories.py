"""In-memory planning repository adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Final
from uuid import UUID

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, InternalError, NotFound
from planner.kernel.ids import (
    EntityId,
    PlanId,
    ProjectId,
    RevisionId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.pagination import Cursor, Page, validate_page_limit
from planner.modules.planning.domain.agent_type import AgentType, AgentTypeId, AgentTypeState
from planner.modules.planning.domain.brief import DesignBrief
from planner.modules.planning.domain.draft import Draft, DraftId, DraftState
from planner.modules.planning.domain.material import MaterialRef
from planner.modules.planning.domain.member import EntityLinks, MemberRef
from planner.modules.planning.domain.plan import Plan, PlanLifecycle, PlanPurpose
from planner.modules.planning.domain.reads import format_timestamp
from planner.modules.planning.domain.revision import RevisionMeta
from planner.modules.planning.domain.specification import EntityKind
from planner.modules.planning.ports import (
    AgentTypeRepository,
    AliasKind,
    DraftRepository,
    MaterialPin,
    PlanCounters,
    PlanListState,
    PlanningQueries,
    PlanRepository,
    PlanSummary,
    RevisionRecord,
    RevisionRepository,
    SpecificationDoc,
)

_PLANNING_KEY: Final = "planning"


@dataclass
class _MemoryPlanningState:
    plans: dict[PlanId, Plan] = field(default_factory=dict[PlanId, Plan])
    aliases: dict[PlanId, list[tuple[str, AliasKind]]] = field(
        default_factory=dict[PlanId, list[tuple[str, AliasKind]]]
    )
    counters: dict[tuple[WorkspaceId, ProjectId], int] = field(
        default_factory=dict[tuple[WorkspaceId, ProjectId], int]
    )
    drafts: dict[DraftId, Draft] = field(default_factory=dict[DraftId, Draft])
    revisions: dict[RevisionId, RevisionRecord] = field(default_factory=dict[RevisionId, RevisionRecord])
    briefs: dict[tuple[PlanId, UUID], DesignBrief] = field(
        default_factory=dict[tuple[PlanId, UUID], DesignBrief]
    )
    identities: dict[PlanId, dict[EntityId, EntityKind]] = field(
        default_factory=dict[PlanId, dict[EntityId, EntityKind]]
    )
    agent_types: dict[AgentTypeId, AgentType] = field(default_factory=dict[AgentTypeId, AgentType])


def _planning_state(state: MemoryBackendState) -> _MemoryPlanningState:
    found = state.modules.get(_PLANNING_KEY)
    if found is None:
        found = _MemoryPlanningState()
        state.modules[_PLANNING_KEY] = found
    if not isinstance(found, _MemoryPlanningState):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "planning memory state is malformed")
    return found


class _PlanningTables:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = _planning_state(state)

    def _writable(self) -> _MemoryPlanningState:
        self._state.core.require_writable()
        return self._tables


class _MemoryPlanRepository(_PlanningTables):
    def get(self, plan_id: PlanId) -> Plan:
        found = self._tables.plans.get(plan_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND, "plan not found", details={"kind": "plan", "ref": str(plan_id)}
            )
        return deepcopy(found)

    def lock(self, plan_id: PlanId) -> Plan:
        return self.get(plan_id)

    def lock_shared(self, plan_id: PlanId) -> Plan:
        return self.get(plan_id)

    def add(self, plan: Plan) -> None:
        tables = self._writable()
        if plan.id in tables.plans:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "plan already exists", details={"plan_id": str(plan.id)})
        tables.plans[plan.id] = deepcopy(plan)
        tables.aliases.setdefault(plan.id, []).append((plan.alias, AliasKind.SHORT))

    def save(self, plan: Plan, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(plan.id)
        if current.row_version != expected_version:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"plan version conflict: expected {expected_version}, actual {current.row_version}",
                details={"expected": expected_version, "actual": current.row_version},
            )
        tables.plans[plan.id] = deepcopy(plan)

    def find_by_alias(self, project_id: ProjectId, alias: str) -> Plan | None:
        for plan in self._tables.plans.values():
            if plan.project_id != project_id:
                continue
            if plan.alias == alias or any(a == alias for a, _ in self._tables.aliases.get(plan.id, ())):
                return deepcopy(plan)
        return None

    def find_by_id_prefix(self, project_id: ProjectId, prefix: str, *, limit: int) -> tuple[Plan, ...]:
        matched = [
            deepcopy(plan)
            for plan in self._tables.plans.values()
            if plan.project_id == project_id and str(plan.id).startswith(prefix)
        ]
        matched.sort(key=lambda p: str(p.id))
        return tuple(matched[:limit])

    def project_plan_refs(self, project_id: ProjectId) -> Mapping[str, PlanId]:
        refs: dict[str, PlanId] = {}
        for plan in self._tables.plans.values():
            if plan.project_id == project_id:
                refs[plan.alias] = plan.id
                refs[f"plan:{plan.id}"] = plan.id
        return refs

    def find_review_requests_plan(self, project_id: ProjectId, *, for_update: bool = False) -> Plan | None:
        del for_update
        for plan in self._tables.plans.values():
            if plan.project_id == project_id and plan.purpose is PlanPurpose.REVIEW_REQUESTS:
                return deepcopy(plan)
        return None

    def superseded_by(self, plan_id: PlanId) -> tuple[PlanId, ...]:
        del plan_id
        return ()

    def add_alias(self, plan_id: PlanId, alias: str, kind: AliasKind) -> None:
        tables = self._writable()
        tables.aliases.setdefault(plan_id, []).append((alias, kind))

    def add_design_brief(self, brief: DesignBrief) -> None:
        self._writable().briefs[(brief.plan_id, brief.id)] = deepcopy(brief)

    def get_design_brief(self, plan_id: PlanId, brief_id: UUID) -> DesignBrief:
        found = self._tables.briefs.get((plan_id, brief_id))
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "design brief not found")
        return deepcopy(found)

    def list_aliases(self, plan_id: PlanId) -> tuple[tuple[str, AliasKind], ...]:
        return tuple(self._tables.aliases.get(plan_id, ()))


class _MemoryPlanCounters(_PlanningTables):
    def allocate_plan_no(self, workspace_id: WorkspaceId, project_id: ProjectId) -> int:
        tables = self._writable()
        key = (workspace_id, project_id)
        nxt = tables.counters.get(key, 0) + 1
        tables.counters[key] = nxt
        return nxt


class _MemoryDraftRepository(_PlanningTables):
    def get(self, draft_id: DraftId) -> Draft:
        found = self._tables.drafts.get(draft_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND, "draft not found", details={"kind": "draft", "ref": str(draft_id)}
            )
        return deepcopy(found)

    def lock(self, draft_id: DraftId) -> Draft:
        return self.get(draft_id)

    def add(self, draft: Draft) -> None:
        tables = self._writable()
        if draft.id in tables.drafts:
            raise Conflict(
                ErrorCode.ALREADY_EXISTS, "draft already exists", details={"draft_id": str(draft.id)}
            )
        tables.drafts[draft.id] = deepcopy(draft)

    def save(self, draft: Draft, *, expected_edit_version: int) -> None:
        tables = self._writable()
        current = self.get(draft.id)
        if current.edit_version != expected_edit_version:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"draft edit_version conflict: expected {expected_edit_version}, got {current.edit_version}",
                details={"expected": expected_edit_version, "actual": current.edit_version},
            )
        tables.drafts[draft.id] = deepcopy(draft)

    def list_for_plan(self, plan_id: PlanId, *, state: DraftState | None) -> tuple[Draft, ...]:
        rows = [
            deepcopy(draft)
            for draft in self._tables.drafts.values()
            if draft.plan_id == plan_id and (state is None or draft.state is state)
        ]
        rows.sort(key=lambda d: (d.created_at, str(d.id)))
        return tuple(rows)

    def lock_open_for_plan(self, plan_id: PlanId) -> tuple[Draft, ...]:
        return self.list_for_plan(plan_id, state=DraftState.OPEN)

    def count_open(self, plan_id: PlanId) -> int:
        return sum(
            1 for d in self._tables.drafts.values() if d.plan_id == plan_id and d.state is DraftState.OPEN
        )


class _MemoryRevisionRepository(_PlanningTables):
    def get_meta(self, revision_id: RevisionId) -> RevisionMeta:
        rec = self._tables.revisions.get(revision_id)
        if rec is None:
            raise NotFound(ErrorCode.NOT_FOUND, "revision not found", details={"ref": str(revision_id)})
        return deepcopy(rec.meta)

    def find_by_number(self, plan_id: PlanId, revision_no: int) -> RevisionMeta | None:
        for rec in self._tables.revisions.values():
            if rec.meta.plan_id == plan_id and rec.meta.revision_no == revision_no:
                return deepcopy(rec.meta)
        return None

    def get_document(self, revision_id: RevisionId) -> SpecificationDoc:
        rec = self._tables.revisions.get(revision_id)
        if rec is None:
            raise NotFound(ErrorCode.NOT_FOUND, "revision not found", details={"ref": str(revision_id)})
        return deepcopy(rec.document)

    def load_typed_document(self, revision_id: RevisionId) -> SpecificationDoc:
        return self.get_document(revision_id)

    def identities(self, plan_id: PlanId) -> Mapping[EntityId, EntityKind]:
        return dict(self._tables.identities.get(plan_id, {}))

    def add(self, record: RevisionRecord) -> None:
        tables = self._writable()
        tables.revisions[record.meta.id] = replace(record, document=deepcopy(record.document))
        idents = tables.identities.setdefault(record.meta.plan_id, {})
        for entity_id, entity_kind in record.new_identities:
            idents[entity_id] = entity_kind

    def list_for_plan(
        self, plan_id: PlanId, *, before_revision_no: int | None, limit: int
    ) -> tuple[RevisionMeta, ...]:
        rows = [
            deepcopy(rec.meta)
            for rec in self._tables.revisions.values()
            if rec.meta.plan_id == plan_id
            and (before_revision_no is None or rec.meta.revision_no < before_revision_no)
        ]
        rows.sort(key=lambda m: m.revision_no, reverse=True)
        return tuple(rows[:limit])


class _MemoryPlanningQueries(_PlanningTables):
    def _summary(self, plan: Plan) -> PlanSummary:
        open_drafts = sum(
            1 for d in self._tables.drafts.values() if d.plan_id == plan.id and d.state is DraftState.OPEN
        )
        current_no = None
        if plan.current_revision_id is not None and plan.current_revision_id in self._tables.revisions:
            current_no = self._tables.revisions[plan.current_revision_id].meta.revision_no
        return {
            "plan_id": str(plan.id),
            "alias": plan.alias,
            "purpose": plan.purpose.value,
            "title": plan.title,
            "lifecycle_state": plan.lifecycle.value,
            "current_revision_id": None
            if plan.current_revision_id is None
            else str(plan.current_revision_id),
            "current_revision_no": current_no,
            "open_drafts": open_drafts,
            "updated_at": format_timestamp(plan.updated_at),
        }

    def list_plans(
        self, project_id: ProjectId, *, state: PlanListState, cursor: Cursor | None, limit: int
    ) -> Page[PlanSummary]:
        del cursor
        limit = validate_page_limit(limit)
        rows = [
            plan
            for plan in self._tables.plans.values()
            if plan.project_id == project_id
            and (
                state == "all"
                or (state == "active" and plan.lifecycle is PlanLifecycle.ACTIVE)
                or (state == "archived" and plan.lifecycle is PlanLifecycle.ARCHIVED)
            )
        ]
        rows.sort(key=lambda p: (p.created_at, str(p.id)))
        return Page(items=tuple(self._summary(p) for p in rows[:limit]), next=None)

    def plan_summary(self, plan_id: PlanId) -> PlanSummary:
        found = self._tables.plans.get(plan_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "plan not found", details={"ref": str(plan_id)})
        return self._summary(found)

    def _kind_of(self, rec: RevisionRecord, entity_id: EntityId, entity: object) -> EntityKind:
        idents = self._tables.identities.get(rec.meta.plan_id, {})
        if entity_id in idents:
            return idents[entity_id]
        return EntityKind(type(entity).__name__.lower())

    def find_member(self, revision_id: RevisionId, display_key: str) -> MemberRef | None:
        rec = self._tables.revisions.get(revision_id)
        if rec is None:
            return None
        try:
            entity = rec.spec.by_key(display_key)
        except KeyError:
            return None
        return MemberRef(
            entity_id=entity.id,
            entity_kind=self._kind_of(rec, entity.id, entity),
            display_key=rec.spec.display_key(entity),
            position=0,
        )

    def find_member_by_id(self, revision_id: RevisionId, entity_id: EntityId) -> MemberRef | None:
        rec = self._tables.revisions.get(revision_id)
        if rec is None:
            return None
        try:
            entity = rec.spec.entity(entity_id)
        except KeyError:
            return None
        return MemberRef(
            entity_id=entity.id,
            entity_kind=self._kind_of(rec, entity.id, entity),
            display_key=rec.spec.display_key(entity),
            position=0,
        )

    def entity_links(self, revision_id: RevisionId, entity_id: EntityId) -> EntityLinks:
        del revision_id, entity_id
        return EntityLinks((), (), (), (), (), (), ())

    def revision_pins(self, revision_id: RevisionId) -> tuple[MaterialPin, ...]:
        rec = self._tables.revisions.get(revision_id)
        return () if rec is None else rec.pins

    def revision_materials(self, revision_id: RevisionId) -> tuple[MaterialRef, ...]:
        del revision_id
        return ()

    def revisions_pinning_file_version(self, file_version_id: UUID) -> tuple[RevisionId, ...]:
        return tuple(
            rev_id
            for rev_id, rec in self._tables.revisions.items()
            if any(pin.file_version_id == file_version_id for pin in rec.pins)
        )

    def first_revision_no_of_member(self, plan_id: PlanId, entity_id: EntityId) -> int | None:
        matches = [
            rec.meta.revision_no
            for rec in self._tables.revisions.values()
            if rec.meta.plan_id == plan_id and any(eid == entity_id for eid, _ in rec.new_identities)
        ]
        return min(matches) if matches else None

    def foreign_entity_ids_in_workspace(
        self,
        workspace_id: WorkspaceId,
        exclude_plan_id: PlanId | None,
        candidate_ids: frozenset[EntityId],
    ) -> frozenset[EntityId]:
        foreign: set[EntityId] = set()
        for plan_id, idents in self._tables.identities.items():
            if plan_id == exclude_plan_id:
                continue
            plan = self._tables.plans.get(plan_id)
            if plan is not None and plan.workspace_id == workspace_id:
                foreign.update(candidate_ids & set(idents))
        return frozenset(foreign)


class _MemoryAgentTypeRepository(_PlanningTables):
    def get(self, agent_type_id: AgentTypeId) -> AgentType:
        found = self._tables.agent_types.get(agent_type_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "agent type not found")
        return deepcopy(found)

    def lock(self, agent_type_id: AgentTypeId) -> AgentType:
        return self.get(agent_type_id)

    def find_by_key(self, scope_id: ScopeId, key: str) -> AgentType | None:
        for item in self._tables.agent_types.values():
            if item.scope_id == scope_id and item.key == key:
                return deepcopy(item)
        return None

    def add(self, agent_type: AgentType) -> None:
        tables = self._writable()
        if agent_type.id in tables.agent_types:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "agent type already exists")
        tables.agent_types[agent_type.id] = deepcopy(agent_type)

    def save(self, agent_type: AgentType, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(agent_type.id)
        if current.version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "agent type version conflict")
        tables.agent_types[agent_type.id] = deepcopy(agent_type)

    def list_for_scope(
        self, scope_id: ScopeId, *, state: AgentTypeState | None = None
    ) -> tuple[AgentType, ...]:
        rows = [
            deepcopy(item)
            for item in self._tables.agent_types.values()
            if item.scope_id == scope_id and (state is None or item.state is state)
        ]
        rows.sort(key=lambda a: (a.key, str(a.id)))
        return tuple(rows)


PLANNING_MEMORY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        PlanRepository: _MemoryPlanRepository,
        PlanCounters: _MemoryPlanCounters,
        DraftRepository: _MemoryDraftRepository,
        RevisionRepository: _MemoryRevisionRepository,
        PlanningQueries: _MemoryPlanningQueries,
        AgentTypeRepository: _MemoryAgentTypeRepository,
    }
)
