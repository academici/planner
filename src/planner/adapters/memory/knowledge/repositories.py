"""In-memory knowledge repository adapters."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, InternalError, NotFound
from planner.kernel.ids import (
    RepositoryId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.pagination import Cursor, Page, validate_page_limit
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

_KNOWLEDGE_KEY: Final = "knowledge"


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


KNOWLEDGE_MEMORY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        MemoryRepository: _MemoryMemoryRepository,
        LessonRepository: _MemoryLessonRepository,
        GraphRepository: _MemoryGraphRepository,
    }
)
