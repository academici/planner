"""``policy.get_intent``: retrieve one intent with its normalized arguments, digest, and approvals."""

from __future__ import annotations

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.ids import ToolIntentId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.policy.application.commands import (
    SELF_PERMISSION,
    approval_single_use,
    intent_scope,
    intent_view,
    require,
)
from planner.modules.policy.domain.tool_intent import IntentState
from planner.modules.policy.generated.intent_approval import IntentApprovalView
from planner.modules.policy.generated.queries import GetIntent
from planner.modules.policy.ports import ApprovalRepository, ToolIntentRepository

__all__ = ["SPEC", "handle"]


def handle(query: GetIntent, ctx: QueryContext, uow: UnitOfWork) -> IntentApprovalView:
    intent = uow.repo(ToolIntentRepository).get(ToolIntentId(query.intent_id))
    require(uow, ctx.clock, ctx.actor, "policy.read", intent.scope_id)
    view = intent_view(intent, uow.repo(ApprovalRepository).for_intent(intent.id)).to_json()
    if query.include_approval_binding:
        view["effect_id"] = str(intent.id)
        if intent.state is IntentState.PROPOSED:
            view["single_use"] = approval_single_use(ctx.config)
    return IntentApprovalView.from_json(view)


SPEC = QuerySpec(
    name="policy.get_intent",
    dto=GetIntent,
    result=IntentApprovalView,
    permission=SELF_PERMISSION,
    permission_alternatives=("policy.read",),
    scope_of=None,
    scope_resolver=intent_scope,
    handler=handle,
)
