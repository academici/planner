"""Project memory and lessons MCP tools."""

from __future__ import annotations

from datetime import timedelta

from planner.entrypoints.mcp.registry import ToolSpec
from planner.entrypoints.mcp.session import McpSession
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, ValidationFailed
from planner.kernel.ids import ScopeId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.knowledge.domain.memory_entry import MemoryEntryId, new_entry
from planner.modules.knowledge.domain.memory_kind import MemoryKind
from planner.modules.knowledge.domain.memory_scope import MemoryScope, MemoryScopeKind
from planner.modules.knowledge.ports import LessonRepository, MemoryRepository

__all__ = ["TOOLS"]


def _memory_search(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Knowledge store unavailable in session"
        )
    raw_query = arguments.get("query")
    query = raw_query if isinstance(raw_query, str) and raw_query.strip() else None
    raw_limit = arguments.get("limit", 20)
    limit = int(raw_limit) if isinstance(raw_limit, int) and 1 <= raw_limit <= 100 else 20
    now = session.app.clock.now()
    scope = MemoryScope(MemoryScopeKind.PROJECT, ScopeId(session.project_id), None, session.workspace_id)
    meta = RequestMeta("mcp-memory-search", Surface.MCP, None, now)
    with session.app.uow_factory(meta, readonly=True) as uow:
        matches = list(uow.repo(MemoryRepository).search_candidates(scope, now=now, query=query))[:limit]
        return {
            "project_id": str(session.project_id),
            "items": [
                {
                    "id": str(item.id),
                    "kind": item.kind.value,
                    "body": item.body,
                    "created_at": item.created_at.isoformat(),
                }
                for item in matches
            ],
        }


def _memory_remember(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Knowledge store unavailable in session"
        )
    body = arguments.get("body")
    if not isinstance(body, str) or not body.strip():
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "body must be a non-empty string")
    raw_kind = str(arguments.get("kind", "fact"))
    try:
        kind = MemoryKind(raw_kind)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid memory kind {raw_kind!r}") from None
    now = session.app.clock.now()
    entry = new_entry(
        entry_id=MemoryEntryId(session.app.ids.new_id()),
        scope=MemoryScope(MemoryScopeKind.PROJECT, ScopeId(session.project_id), None, session.workspace_id),
        kind=kind,
        body=body.strip(),
        created_at=now,
        expires_at=now + timedelta(hours=24),
        created_by=session.actor.principal_id,
        writer=session.actor.display_name,
        source="mcp",
    )
    meta = RequestMeta("mcp-memory-remember", Surface.MCP, None, now)
    with session.app.uow_factory(meta, readonly=False) as uow:
        uow.repo(MemoryRepository).add(entry)
        uow.commit()
    return {"id": str(entry.id), "kind": entry.kind.value, "body": entry.body}


def _lessons_list(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE, "Knowledge store unavailable in session"
        )
    raw_limit = arguments.get("limit", 20)
    limit = int(raw_limit) if isinstance(raw_limit, int) and 1 <= raw_limit <= 100 else 20
    meta = RequestMeta("mcp-lessons-list", Surface.MCP, None, session.app.clock.now())
    with session.app.uow_factory(meta, readonly=True) as uow:
        rows = uow.repo(LessonRepository).effective(
            (ScopeId(session.project_id), ScopeId(session.workspace_id))
        )
        return {
            "project_id": str(session.project_id),
            "items": [
                {
                    "id": str(row.id),
                    "kind": row.kind.value,
                    "trigger": row.trigger,
                    "action": row.action,
                    "confidence": row.confidence,
                }
                for row in rows[:limit]
            ],
        }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="planner_memory_search",
        description="Search live ephemeral project memory entries.",
        module="knowledge",
        permission="memory.read",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
        handler=_memory_search,
    ),
    ToolSpec(
        name="planner_memory_remember",
        description="Store a bounded ephemeral memory entry for the current project.",
        module="knowledge",
        permission="memory.write",
        input_schema={
            "type": "object",
            "required": ["body"],
            "properties": {
                "body": {"type": "string", "minLength": 1, "maxLength": 800},
                "kind": {"type": "string", "enum": ["context", "fact", "blocker", "coordination"]},
            },
            "additionalProperties": False,
        },
        handler=_memory_remember,
    ),
    ToolSpec(
        name="planner_lessons_list",
        description="List active curated lessons applicable to the current project.",
        module="knowledge",
        permission="lesson.read",
        input_schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100}},
            "additionalProperties": False,
        },
        handler=_lessons_list,
    ),
)
