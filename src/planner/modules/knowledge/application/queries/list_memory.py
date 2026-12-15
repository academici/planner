"""Paginate memory in one authorized scope."""

from datetime import timedelta
from typing import Any, cast

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.pagination import DEFAULT_PAGE_LIMIT, Cursor
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.knowledge.application.scopes import project_memory_scope, project_ref, requested_scope
from planner.modules.knowledge.application.views import memory_view
from planner.modules.knowledge.domain.memory_scope import allowed_scopes, ensure_scope_allowed
from planner.modules.knowledge.generated.queries import ListMemory
from planner.modules.knowledge.generated.settings import KnowledgeSettings
from planner.modules.knowledge.generated.views import MemoryView, memory_view_from_json
from planner.modules.knowledge.ports import MemoryRepository


def handle(query: dict[str, Any], ctx: QueryContext, uow: UnitOfWork) -> MemoryView:
    project = project_memory_scope(uow, query["project_id"])
    settings = ctx.config.section(KnowledgeSettings).memory
    target = query.get("scope")
    scope = project if target is None else requested_scope(target["kind"], target.get("namespace"), project)
    ensure_scope_allowed(scope, allowed_scopes(project, settings.namespaces))
    after = query.get("after")
    now = ctx.clock.now()
    page = uow.repo(MemoryRepository).list(
        scope,
        now=now,
        include_expired=query.get("include_expired", False),
        after=Cursor(after) if after is not None else None,
        limit=query.get("limit", DEFAULT_PAGE_LIMIT),
        created_after=now - timedelta(hours=settings.max_ttl_hours),
    )
    return memory_view_from_json(
        {
            "items": [memory_view(row) for row in page.items],
            "next_cursor": page.next,
            "has_more": page.next is not None,
        }
    )


SPEC = QuerySpec(
    name="knowledge.list_memory",
    dto=cast("type[dict[str, Any]]", ListMemory),
    result=MemoryView,
    permission="memory.read",
    scope_of=lambda query: project_ref(query["project_id"]),
    handler=handle,
)
