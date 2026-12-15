"""``policy.deny_intent``: a human refuses a proposed or approved intent."""

from __future__ import annotations

from planner.application_bus.context import CommandContext
from planner.application_bus.registry import CommandSpec, IdempotencyMode
from planner.kernel.ids import ToolIntentId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.versions import ExpectedVersion, check_expected
from planner.modules.policy.application.commands import (
    SELF_PERMISSION,
    intent_scope,
    require,
    require_human,
)
from planner.modules.policy.domain.approval import ApprovalId, denial
from planner.modules.policy.domain.events import IntentDenied
from planner.modules.policy.domain.tool_intent import DeniedReason, deny
from planner.modules.policy.generated.commands import DenyIntent
from planner.modules.policy.generated.results import DenyIntentResult
from planner.modules.policy.ports import ApprovalRepository, ToolIntentRepository

__all__ = ["SPEC", "handle"]

_PERMISSION = "intent.approve"


def handle(cmd: DenyIntent, ctx: CommandContext, uow: UnitOfWork) -> DenyIntentResult:
    require_human(ctx.actor)
    intents = uow.repo(ToolIntentRepository)
    intent = intents.get_for_update(ToolIntentId(cmd.intent_id))
    require(uow, ctx.clock, ctx.actor, _PERMISSION, intent.scope_id)
    check_expected(intent.row_version, ExpectedVersion(cmd.expected_row_version))
    denied = deny(intent, DeniedReason.BY_APPROVER)
    uow.repo(ApprovalRepository).add(
        denial(
            intent,
            approval_id=ApprovalId(ctx.ids.new_id()),
            approver_id=ctx.actor.principal_id,
            now=ctx.clock.now(),
            reason=cmd.reason,
        )
    )
    intents.save(denied, expected_version=intent.row_version)
    uow.record(
        IntentDenied(
            intent_id=denied.id,
            workspace_id=denied.workspace_id,
            by=ctx.actor.principal_id,
            reason=cmd.reason,
        )
    )
    return DenyIntentResult(intent_id=denied.id, state=denied.state.value)


SPEC = CommandSpec(
    name="policy.deny_intent",
    dto=DenyIntent,
    result=DenyIntentResult,
    permission=SELF_PERMISSION,
    permission_alternatives=(_PERMISSION,),
    scope_of=None,
    scope_resolver=intent_scope,
    idempotency=IdempotencyMode.OPTIONAL,
    handler=handle,
)
