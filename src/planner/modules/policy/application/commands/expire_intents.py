"""``policy.expire_intents`` (internal): sweep overdue proposed or approved intents."""

from __future__ import annotations

from planner.application_bus.context import CommandContext
from planner.application_bus.registry import CommandSpec, IdempotencyMode
from planner.kernel.actor import PrincipalKind
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.policy.domain.events import IntentResolved
from planner.modules.policy.domain.tool_intent import expire
from planner.modules.policy.generated.commands import ExpireIntents
from planner.modules.policy.generated.results import ExpireIntentsResult
from planner.modules.policy.ports import ToolIntentRepository

__all__ = ["SPEC", "handle"]


def handle(cmd: ExpireIntents, ctx: CommandContext, uow: UnitOfWork) -> ExpireIntentsResult:
    intents = uow.repo(ToolIntentRepository)
    due = intents.expired(ctx.clock.now(), limit=cmd.limit)
    for intent in due:
        expired = expire(intent)
        intents.save(expired, expected_version=intent.row_version)
        uow.record(IntentResolved(intent_id=expired.id, workspace_id=expired.workspace_id, outcome="expired"))
    return ExpireIntentsResult(expired=len(due))


SPEC = CommandSpec(
    name="policy.expire_intents",
    dto=ExpireIntents,
    result=ExpireIntentsResult,
    permission="system.internal",
    scope_of=None,
    idempotency=IdempotencyMode.OPTIONAL,
    handler=handle,
    internal=True,
    allowed_kinds=frozenset({PrincipalKind.SERVICE}),
)
