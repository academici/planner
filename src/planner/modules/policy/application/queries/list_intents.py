"""``policy.list_intents``: intents of a workspace ordered by ``(created_at, id)``."""

from __future__ import annotations

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.ids import ScopeId, WorkspaceId
from planner.kernel.pagination import DEFAULT_PAGE_LIMIT
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.policy.domain.tool_intent import IntentState
from planner.modules.policy.generated.queries import ListIntents
from planner.modules.policy.generated.views import EffectKind, IntentSummaryView, IntentsView, RiskClass
from planner.modules.policy.ports import ToolIntentRepository

__all__ = ["SPEC", "handle"]


def handle(query: ListIntents, ctx: QueryContext, uow: UnitOfWork) -> IntentsView:
    del ctx
    page = uow.repo(ToolIntentRepository).list(
        workspace_id=WorkspaceId(query.workspace_id),
        scope_id=None if query.scope_id is None else ScopeId(query.scope_id),
        state=None if query.state is None else IntentState(query.state),
        after=query.after,
        limit=DEFAULT_PAGE_LIMIT if query.limit is None else query.limit,
    )
    return IntentsView(
        items=tuple(
            IntentSummaryView(
                intent_id=item.id,
                kind=EffectKind(item.kind.value),
                risk=RiskClass(item.risk.value),
                state=item.state.value,
                subject_ref=item.subject_ref,
                created_at=item.created_at,
                expires_at=item.expires_at,
            )
            for item in page.items
        ),
        next_cursor=page.next,
    )


SPEC = QuerySpec(
    name="policy.list_intents",
    dto=ListIntents,
    result=IntentsView,
    permission="policy.read",
    scope_of=lambda query: ScopeRef(ScopeKind.WORKSPACE, ScopeId(query.workspace_id)),
    handler=handle,
)
