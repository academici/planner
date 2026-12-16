"""Stage note recording MCP tool."""

from __future__ import annotations

import re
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
from planner.modules.knowledge.ports import MemoryRepository

__all__ = ["TOOLS"]


_WRITER_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def _writer_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
    if slug and not slug[0].isalpha():
        slug = f"w_{slug}"
    slug = slug[:32]
    return slug if _WRITER_RE.fullmatch(slug) else "stage_mcp"


def _record_note(session: McpSession, arguments: JsonObject) -> JsonValue:
    if session.app is None:
        raise CapabilityUnavailable(ErrorCode.CAPABILITY_UNAVAILABLE, "Note storage unavailable in session")
    body = arguments.get("note")
    if not isinstance(body, str) or not body.strip():
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "note must be a non-empty string")
    now = session.app.clock.now()
    entry_id = MemoryEntryId(session.app.ids.new_id())
    entry = new_entry(
        entry_id=entry_id,
        scope=MemoryScope(
            MemoryScopeKind.PROJECT,
            ScopeId(session.project_id),
            None,
            session.workspace_id,
        ),
        kind=MemoryKind.CONTEXT,
        body=body.strip(),
        created_at=now,
        expires_at=now + timedelta(hours=24),
        created_by=session.actor.principal_id,
        writer=_writer_slug(session.actor.display_name),
        source="mcp",
    )
    meta = RequestMeta("mcp-record-note", Surface.MCP, None, now)
    with session.app.uow_factory(meta, readonly=False) as uow:
        uow.repo(MemoryRepository).add(entry)
        uow.commit()
    return {
        "note_id": str(entry.id),
        "project_id": str(session.project_id),
        "assignment_id": None if session.assignment_id is None else str(session.assignment_id),
        "task_id": None if session.task_id is None else str(session.task_id),
        "recorded_at": now.isoformat(),
    }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="planner_record_note",
        description="Record a structured stage note for the active assignment or project.",
        module="execution",
        permission="step.note",
        input_schema={
            "type": "object",
            "required": ["note"],
            "properties": {"note": {"type": "string", "minLength": 1, "maxLength": 800}},
            "additionalProperties": False,
        },
        handler=_record_note,
    ),
)
