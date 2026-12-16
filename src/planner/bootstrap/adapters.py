"""Repository factory tables for memory and PostgreSQL backends."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from importlib import import_module
from types import MappingProxyType
from typing import Any, Final, cast
from uuid import UUID

from planner.adapters.memory import (
    CONTEXT_REPOSITORIES,
    EXECUTION_REPOSITORIES,
    POLICY_REPOSITORIES,
    RUNTIMES_REPOSITORIES,
)
from planner.adapters.memory.access import REPOSITORIES as ACCESS_REPOSITORIES
from planner.adapters.memory.artifacts import REPOSITORIES as ARTIFACTS_REPOSITORIES
from planner.adapters.memory.config_store import MemoryConfigStore
from planner.adapters.memory.core import REPOSITORIES as CORE_REPOSITORIES
from planner.adapters.memory.core.state import MemoryBackendState
from planner.adapters.memory.settings import REPOSITORIES as SETTINGS_REPOSITORIES
from planner.adapters.memory.uow import MemoryRepoFactories
from planner.adapters.memory.workspace import REPOSITORIES as WORKSPACE_REPOSITORIES
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, InternalError, NotFound
from planner.kernel.ids import (
    EntityId,
    PlanId,
    PrincipalId,
    ProjectId,
    RepositoryId,
    ResourceVersionId,
    RevisionId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.pagination import Cursor, Page, validate_page_limit
from planner.modules.extensions.domain.keys import PackId, PackSlug, PackVersionId, ResourceKey, SemVer
from planner.modules.extensions.domain.kinds import ResourceKind
from planner.modules.extensions.domain.pack import (
    Pack,
    PackState,
    PackTrust,
    PackVersion,
    PackVersionSummary,
)
from planner.modules.extensions.domain.pinned_registry import PinnedResource
from planner.modules.extensions.domain.quarantine import QuarantineEntry
from planner.modules.extensions.domain.resource import (
    Resource,
    ResourceVersion,
    ResourceVersionSummary,
    ResourceVersionWithBodies,
)
from planner.modules.extensions.ports import (
    PackRepository,
    PinnedResourceRepository,
    QuarantineRepository,
    ResourceRepository,
)
from planner.modules.knowledge.domain.contracts import Adjacency, CandidateId, ReplaceStats
from planner.modules.knowledge.domain.graph import GraphEdge, GraphNode, GraphNodeId
from planner.modules.knowledge.domain.graph_index import GraphIndex
from planner.modules.knowledge.domain.lesson import Lesson, LessonId, LessonKind, LessonState
from planner.modules.knowledge.domain.memory_entry import MemoryEntry, MemoryEntryId, MemoryState
from planner.modules.knowledge.domain.memory_kind import MemoryKind
from planner.modules.knowledge.domain.memory_scope import MemoryScope
from planner.modules.knowledge.ports import (
    GraphRepository,
    LessonRepository,
    MemoryRepository,
    lesson_filters,
    page_of,
    start_after,
)
from planner.modules.planning.domain.agent_type import AgentType, AgentTypeId, AgentTypeState
from planner.modules.planning.domain.brief import DesignBrief
from planner.modules.planning.domain.draft import Draft, DraftId, DraftState
from planner.modules.planning.domain.material import MaterialRef
from planner.modules.planning.domain.member import EntityLinks, MemberRef
from planner.modules.planning.domain.plan import Plan, PlanLifecycle, PlanPurpose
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
from planner.platform.config.store import ConfigStore

__all__ = [
    "memory_repository_table",
    "postgres_repository_table",
]

_PLANNING_KEY: Final = "planning"
_KNOWLEDGE_KEY: Final = "knowledge"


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
            "workspace_id": str(plan.workspace_id),
            "project_id": str(plan.project_id),
            "alias": plan.alias,
            "purpose": plan.purpose.value,
            "title": plan.title,
            "lifecycle": plan.lifecycle.value,
            "current_revision_id": None
            if plan.current_revision_id is None
            else str(plan.current_revision_id),
            "current_revision_no": current_no,
            "open_draft_count": open_drafts,
            "row_version": plan.row_version,
            "created_at": plan.created_at.isoformat(),
            "updated_at": plan.updated_at.isoformat(),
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


@dataclass
class _MemoryKnowledgeState:
    memory: dict[MemoryEntryId, MemoryEntry] = field(default_factory=dict[MemoryEntryId, MemoryEntry])
    lessons: dict[LessonId, Lesson] = field(default_factory=dict[LessonId, Lesson])
    nodes: dict[tuple[WorkspaceId, str], GraphNode] = field(
        default_factory=dict[tuple[WorkspaceId, str], GraphNode]
    )
    edges: list[GraphEdge] = field(default_factory=list[GraphEdge])
    indexes: list[GraphIndex] = field(default_factory=list[GraphIndex])


def _knowledge_state(state: MemoryBackendState) -> _MemoryKnowledgeState:
    found = state.modules.get(_KNOWLEDGE_KEY)
    if found is None:
        found = _MemoryKnowledgeState()
        state.modules[_KNOWLEDGE_KEY] = found
    if not isinstance(found, _MemoryKnowledgeState):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "knowledge memory state is malformed")
    return found


class _KnowledgeTables:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables = _knowledge_state(state)

    def _writable(self) -> _MemoryKnowledgeState:
        self._state.core.require_writable()
        return self._tables


class _MemoryMemoryRepository(_KnowledgeTables):
    def lock_scope(self, scope: MemoryScope) -> None:
        del scope

    def add(self, entry: MemoryEntry) -> None:
        tables = self._writable()
        if entry.id in tables.memory:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "memory entry already exists")
        tables.memory[entry.id] = deepcopy(entry)

    def get(self, entry_id: MemoryEntryId) -> MemoryEntry:
        found = self._tables.memory.get(entry_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "memory entry not found", details={"ref": str(entry_id)})
        return deepcopy(found)

    def save(self, entry: MemoryEntry, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(entry.id)
        if current.row_version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "memory entry version conflict")
        tables.memory[entry.id] = deepcopy(entry)

    def count_live(
        self,
        scope: MemoryScope,
        *,
        now: datetime,
        exclude_kinds: frozenset[MemoryKind],
        created_after: datetime | None = None,
    ) -> int:
        return sum(
            1
            for item in self._tables.memory.values()
            if item.scope == scope
            and item.state is MemoryState.LIVE
            and item.expires_at > now
            and item.kind not in exclude_kinds
            and (created_after is None or item.created_at >= created_after)
        )

    def live_handoff(self, scope: MemoryScope, *, now: datetime) -> MemoryEntry | None:
        matches = [
            item
            for item in self._tables.memory.values()
            if item.scope == scope
            and item.kind is MemoryKind.ACTIVE_HANDOFF
            and item.state is MemoryState.LIVE
            and item.expires_at > now
        ]
        matches.sort(key=lambda item: (item.created_at, str(item.id)), reverse=True)
        return deepcopy(matches[0]) if matches else None

    def search_candidates(
        self,
        scope: MemoryScope,
        *,
        now: datetime,
        query: str | None,
        created_after: datetime | None = None,
    ) -> Iterator[MemoryEntry]:
        needle = None if query is None else query.strip().lower()
        rows = [
            deepcopy(item)
            for item in self._tables.memory.values()
            if item.scope == scope
            and item.state is MemoryState.LIVE
            and item.expires_at > now
            and (created_after is None or item.created_at >= created_after)
            and (not needle or needle in item.body.lower())
        ]
        rows.sort(key=lambda item: str(item.id), reverse=True)
        return iter(rows)

    def list(
        self,
        scope: MemoryScope,
        *,
        now: datetime,
        include_expired: bool,
        after: Cursor | None,
        limit: int,
        created_after: datetime | None = None,
    ) -> Page[MemoryEntry]:
        del after
        limit = validate_page_limit(limit)
        rows = [
            deepcopy(item)
            for item in self._tables.memory.values()
            if item.scope == scope
            and (include_expired or (item.state is MemoryState.LIVE and item.expires_at > now))
            and (created_after is None or item.created_at >= created_after)
        ]
        rows.sort(key=lambda item: (item.created_at, str(item.id)), reverse=True)
        return page_of(
            rows, limit, f"mem:{scope.scope_id}", lambda item: (item.created_at, UUID(str(item.id)))
        )

    def expire_due(self, *, now: datetime, batch: int) -> int:
        from planner.modules.knowledge.domain.memory_entry import expire

        tables = self._writable()
        count = 0
        for entry_id, item in list(tables.memory.items()):
            if count >= batch:
                break
            if item.state is MemoryState.LIVE and item.expires_at <= now:
                tables.memory[entry_id] = expire(item, now)
                count += 1
        return count

    def purge_older_than(self, *, before: datetime, batch: int) -> int:
        tables = self._writable()
        count = 0
        for entry_id, item in list(tables.memory.items()):
            if count >= batch:
                break
            if (
                item.state is not MemoryState.LIVE
                and item.state_changed_at is not None
                and item.state_changed_at <= before
            ):
                del tables.memory[entry_id]
                count += 1
        return count


class _MemoryLessonRepository(_KnowledgeTables):
    def add(self, lesson: Lesson) -> None:
        tables = self._writable()
        if lesson.id in tables.lessons:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "lesson already exists")
        tables.lessons[lesson.id] = deepcopy(lesson)

    def get(self, lesson_id: LessonId) -> Lesson:
        found = self._tables.lessons.get(lesson_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "lesson not found", details={"ref": str(lesson_id)})
        return deepcopy(found)

    def save(self, lesson: Lesson, *, expected_version: int, now: datetime | None = None) -> None:
        del now
        tables = self._writable()
        current = self.get(lesson.id)
        if current.row_version != expected_version:
            raise Conflict(ErrorCode.VERSION_CONFLICT, "lesson version conflict")
        tables.lessons[lesson.id] = deepcopy(lesson)

    def list(
        self,
        scope_ids: tuple[ScopeId, ...] | None,
        *,
        state: LessonState | None,
        after: Cursor | None,
        limit: int,
        kind: LessonKind | None = None,
        workspace_id: WorkspaceId | None = None,
    ) -> Page[Lesson]:
        limit = validate_page_limit(limit)
        flt = lesson_filters(scope_ids, state, kind, workspace_id)
        when, row_id = start_after(after, flt)
        rows = [
            deepcopy(item)
            for item in self._tables.lessons.values()
            if (scope_ids is None or item.scope_id in scope_ids)
            and (state is None or item.state is state)
            and (kind is None or item.kind is kind)
            and (workspace_id is None or item.workspace_id == workspace_id)
        ]
        rows.sort(key=lambda item: (item.promoted_at, str(item.id)))
        if when is not None and row_id is not None:
            rows = [item for item in rows if (item.promoted_at, UUID(str(item.id))) > (when, row_id)]
        return page_of(rows, limit, flt, lambda item: (item.promoted_at, UUID(str(item.id))))

    def effective(self, scope_ids: tuple[ScopeId, ...]) -> tuple[Lesson, ...]:
        rows = [
            deepcopy(item)
            for item in self._tables.lessons.values()
            if item.scope_id in scope_ids and item.state is LessonState.CURATED
        ]
        rows.sort(key=lambda item: (item.confidence, str(item.id)), reverse=True)
        return tuple(rows)

    def by_candidate(self, candidate_id: CandidateId) -> Lesson | None:
        for item in self._tables.lessons.values():
            if item.candidate_id == candidate_id:
                return deepcopy(item)
        return None


class _MemoryGraphRepository(_KnowledgeTables):
    def upsert_nodes(self, nodes: tuple[GraphNode, ...]) -> Mapping[str, GraphNodeId]:
        tables = self._writable()
        ids: dict[str, GraphNodeId] = {}
        for node in nodes:
            tables.nodes[(node.workspace_id, node.node_key)] = deepcopy(node)
            ids[node.node_key] = node.id
        return ids

    def replace_from_source(
        self,
        workspace_id: WorkspaceId,
        source: str,
        repository_id: RepositoryId | None,
        nodes: tuple[GraphNode, ...],
        edges: tuple[GraphEdge, ...],
    ) -> ReplaceStats:
        tables = self._writable()
        for key, existing in list(tables.nodes.items()):
            if (
                key[0] == workspace_id
                and existing.source == source
                and existing.repository_id == repository_id
            ):
                del tables.nodes[key]
        for node in nodes:
            tables.nodes[(workspace_id, node.node_key)] = deepcopy(node)
        tables.edges.extend(deepcopy(e) for e in edges)
        return {"nodes": len(nodes), "edges": len(edges)}

    def add_index(self, index: GraphIndex) -> None:
        self._writable().indexes.append(deepcopy(index))

    def latest_index(
        self, workspace_id: WorkspaceId, source: str, repository_id: RepositoryId | None
    ) -> GraphIndex | None:
        matches = [
            idx
            for idx in self._tables.indexes
            if idx.workspace_id == workspace_id
            and idx.source == source
            and idx.repository_id == repository_id
        ]
        return deepcopy(matches[-1]) if matches else None

    def indexes_for(
        self, workspace_id: WorkspaceId, keys: frozenset[tuple[str, RepositoryId | None]]
    ) -> Mapping[tuple[str, RepositoryId | None], GraphIndex]:
        result: dict[tuple[str, RepositoryId | None], GraphIndex] = {}
        for source, repo_id in keys:
            found = self.latest_index(workspace_id, source, repo_id)
            if found is not None:
                result[(source, repo_id)] = found
        return result

    def latest_indexes(
        self,
        workspace_id: WorkspaceId,
        *,
        source: str | None,
        repository_id: RepositoryId | None,
    ) -> tuple[GraphIndex, ...]:
        matches = [
            deepcopy(idx)
            for idx in self._tables.indexes
            if idx.workspace_id == workspace_id
            and (source is None or idx.source == source)
            and (repository_id is None or idx.repository_id == repository_id)
        ]
        return tuple(matches)

    def neighborhood(
        self, workspace_id: WorkspaceId, roots: tuple[GraphNodeId, ...], *, depth: int, max_nodes: int
    ) -> Adjacency:
        del workspace_id, roots, depth, max_nodes
        return {"nodes": [], "edges": [], "truncated": False}

    def node_by_key(self, workspace_id: WorkspaceId, node_key: str) -> GraphNode | None:
        found = self._tables.nodes.get((workspace_id, node_key))
        return None if found is None else deepcopy(found)


@dataclass
class _ExtensionsTables:
    packs: dict[PackId, Pack] = field(default_factory=dict[PackId, Pack])
    pack_versions: dict[PackVersionId, PackVersion] = field(default_factory=dict[PackVersionId, PackVersion])
    resources: dict[tuple[ResourceKind, ResourceKey], Resource] = field(
        default_factory=dict[tuple[ResourceKind, ResourceKey], Resource]
    )
    resource_versions: dict[ResourceVersionId, ResourceVersion] = field(
        default_factory=dict[ResourceVersionId, ResourceVersion]
    )
    resource_bodies: dict[ResourceVersionId, dict[str, bytes]] = field(
        default_factory=dict[ResourceVersionId, dict[str, bytes]]
    )
    quarantined: dict[ResourceVersionId, QuarantineEntry] = field(
        default_factory=dict[ResourceVersionId, QuarantineEntry]
    )
    pinned: dict[tuple[ScopeId, ResourceKind, ResourceKey, SemVer], PinnedResource] = field(
        default_factory=dict[tuple[ScopeId, ResourceKind, ResourceKey, SemVer], PinnedResource]
    )


def _extensions_tables(state: MemoryBackendState) -> _ExtensionsTables:
    found = state.modules.get("extensions")
    if found is None:
        found = _ExtensionsTables()
        state.modules["extensions"] = found
    if not isinstance(found, _ExtensionsTables):
        raise InternalError(ErrorCode.INTERNAL_ERROR, "extensions memory state is malformed")
    return found


class _MemoryPackRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def lock_registry(self) -> None:
        return None

    def get(self, pack_id: PackId) -> Pack:
        found = self._tables.packs.get(pack_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Pack not found", details={"pack_id": str(pack_id)})
        return deepcopy(found)

    def find_by_slug(self, slug: PackSlug) -> Pack | None:
        for pack in self._tables.packs.values():
            if pack.slug == slug:
                return deepcopy(pack)
        return None

    def add(self, pack: Pack) -> None:
        self._tables.packs[pack.id] = deepcopy(pack)

    def get_version(self, version_id: PackVersionId) -> PackVersion:
        found = self._tables.pack_versions.get(version_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Pack version not found")
        return deepcopy(found)

    def find_version(self, pack_id: PackId, version: SemVer) -> PackVersion | None:
        for pv in self._tables.pack_versions.values():
            if pv.pack_id == pack_id and pv.version == version:
                return deepcopy(pv)
        return None

    def list_versions(
        self, pack_id: PackId | None = None, *, state: PackState | None = None
    ) -> tuple[PackVersionSummary, ...]:
        items: list[PackVersionSummary] = []
        for pv in self._tables.pack_versions.values():
            if pack_id is not None and pv.pack_id != pack_id:
                continue
            if state is not None and pv.state is not state:
                continue
            pack = self._tables.packs.get(pv.pack_id)
            if pack is None:
                continue
            items.append(
                PackVersionSummary(
                    version_id=pv.id,
                    pack_id=pv.pack_id,
                    slug=pack.slug,
                    title=pack.title,
                    trust=pack.trust,
                    version=pv.version,
                    digest=pv.digest,
                    priority=pv.manifest.priority,
                    state=pv.state,
                    installed_at=pv.installed_at,
                )
            )
        return tuple(items)

    def add_version(self, version: PackVersion) -> None:
        self._tables.pack_versions[version.id] = deepcopy(version)

    def set_version_state(self, version_id: PackVersionId, state: PackState) -> None:
        found = self._tables.pack_versions.get(version_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Pack version not found")
        self._tables.pack_versions[version_id] = replace(found, state=state)


class _MemoryResourceRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def find(self, kind: ResourceKind, key: ResourceKey) -> Resource | None:
        found = self._tables.resources.get((kind, key))
        return None if found is None else deepcopy(found)

    def add(self, resource: Resource) -> None:
        self._tables.resources[(resource.kind, resource.key)] = deepcopy(resource)

    def add_version(self, version: ResourceVersion, file_bodies: Mapping[str, bytes]) -> None:
        self._tables.resource_versions[version.id] = deepcopy(version)
        self._tables.resource_bodies[version.id] = dict(file_bodies)

    def get_version(
        self, version_id: ResourceVersionId, *, include_bodies: bool = False
    ) -> ResourceVersionWithBodies:
        found = self._tables.resource_versions.get(version_id)
        if found is None:
            raise NotFound(ErrorCode.NOT_FOUND, "Resource version not found")
        bodies = dict(self._tables.resource_bodies.get(version_id, {})) if include_bodies else None
        return ResourceVersionWithBodies(version=deepcopy(found), bodies=bodies)

    def versions_of(
        self, kind: ResourceKind, key: ResourceKey, pack_version_ids: Sequence[PackVersionId]
    ) -> tuple[ResourceVersionSummary, ...]:
        allowed = set(pack_version_ids)
        return tuple(
            ResourceVersionSummary(
                id=rv.id,
                kind=rv.kind,
                key=rv.key,
                pack_version_id=rv.pack_version_id,
                version=rv.version,
                digest=rv.digest,
                verdict=rv.compat.verdict,
            )
            for rv in self._tables.resource_versions.values()
            if rv.kind is kind and rv.key == key and rv.pack_version_id in allowed
        )

    def list_in_pack_versions(
        self, pack_version_ids: Sequence[PackVersionId], *, kind: ResourceKind | None
    ) -> tuple[ResourceVersionSummary, ...]:
        allowed = set(pack_version_ids)
        return tuple(
            ResourceVersionSummary(
                id=rv.id,
                kind=rv.kind,
                key=rv.key,
                pack_version_id=rv.pack_version_id,
                version=rv.version,
                digest=rv.digest,
                verdict=rv.compat.verdict,
            )
            for rv in self._tables.resource_versions.values()
            if rv.pack_version_id in allowed and (kind is None or rv.kind is kind)
        )

    def owner_trust(self, kind: ResourceKind, key: ResourceKey) -> PackTrust | None:
        res = self._tables.resources.get((kind, key))
        if res is None:
            return None
        pack = self._tables.packs.get(res.first_pack_id)
        return None if pack is None else pack.trust


class _MemoryQuarantineRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def quarantined_ids(self, version_ids: Sequence[ResourceVersionId]) -> frozenset[ResourceVersionId]:
        wanted = set(version_ids)
        return frozenset(vid for vid in wanted if vid in self._tables.quarantined)

    def add(self, entry: QuarantineEntry) -> None:
        self._tables.quarantined[entry.version_id] = deepcopy(entry)

    def release(self, version_id: ResourceVersionId, *, by: PrincipalId, reason: str, at: datetime) -> None:
        del by, reason, at
        self._tables.quarantined.pop(version_id, None)


class _MemoryPinnedResourceRepository:
    def __init__(self, state: MemoryBackendState) -> None:
        self._tables = _extensions_tables(state)

    def pin(self, entry: PinnedResource) -> PinnedResource:
        self._tables.pinned[(entry.scope_id, entry.kind, entry.key, entry.version)] = entry
        return entry

    def find(
        self,
        scope_id: ScopeId,
        kind: ResourceKind,
        key: ResourceKey,
        *,
        version: SemVer | None = None,
        digest: str | None = None,
    ) -> PinnedResource | None:
        for entry in self._tables.pinned.values():
            if entry.scope_id != scope_id or entry.kind is not kind or entry.key != key:
                continue
            if version is not None and entry.version != version:
                continue
            if digest is not None and entry.digest != digest:
                continue
            return entry
        return None

    def list_for_scope(
        self, scope_id: ScopeId, *, kind: ResourceKind | None = None
    ) -> tuple[PinnedResource, ...]:
        return tuple(
            entry
            for entry in self._tables.pinned.values()
            if entry.scope_id == scope_id and (kind is None or entry.kind is kind)
        )


EXTENSIONS_MEMORY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        PackRepository: _MemoryPackRepository,
        ResourceRepository: _MemoryResourceRepository,
        QuarantineRepository: _MemoryQuarantineRepository,
        PinnedResourceRepository: _MemoryPinnedResourceRepository,
    }
)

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

KNOWLEDGE_MEMORY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        MemoryRepository: _MemoryMemoryRepository,
        LessonRepository: _MemoryLessonRepository,
        GraphRepository: _MemoryGraphRepository,
    }
)


def memory_repository_table(
    extra: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType({}),
) -> MemoryRepoFactories:
    """Merge all in-memory repository factories for control-plane composition."""
    merged: dict[type, Callable[[MemoryBackendState], object]] = {}
    for table in (
        CORE_REPOSITORIES,
        {ConfigStore: MemoryConfigStore},
        ACCESS_REPOSITORIES,
        SETTINGS_REPOSITORIES,
        WORKSPACE_REPOSITORIES,
        ARTIFACTS_REPOSITORIES,
        POLICY_REPOSITORIES,
        RUNTIMES_REPOSITORIES,
        CONTEXT_REPOSITORIES,
        EXECUTION_REPOSITORIES,
        EXTENSIONS_MEMORY_REPOSITORIES,
        PLANNING_MEMORY_REPOSITORIES,
        KNOWLEDGE_MEMORY_REPOSITORIES,
        extra,
    ):
        merged.update(table)
    return MappingProxyType(merged)


def postgres_repository_table() -> Mapping[type, Callable[[Any], object]]:
    """Lazily assemble PostgreSQL repository factories (requires psycopg at runtime)."""
    from planner.adapters.postgres.config_store import PostgresConfigStore

    adapter_modules = (
        "planner.adapters.postgres.core",
        "planner.adapters.postgres.access",
        "planner.adapters.postgres.settings",
        "planner.adapters.postgres.workspace",
        "planner.adapters.postgres.artifacts",
        "planner.adapters.postgres.policy",
        "planner.adapters.postgres.extensions",
        "planner.adapters.postgres.runtimes",
        "planner.adapters.postgres.planning",
        "planner.adapters.postgres.context",
        "planner.adapters.postgres.execution",
        "planner.adapters.postgres.knowledge",
        "planner.adapters.postgres.learning",
        "planner.adapters.postgres.exports",
    )
    merged: dict[type, Callable[[Any], object]] = {ConfigStore: PostgresConfigStore}
    for mod_name in adapter_modules:
        mod = import_module(mod_name)
        table = cast("Mapping[type, Callable[[Any], object]]", mod.REPOSITORIES)
        merged.update(table)
    return MappingProxyType(merged)
