"""``policy.effective_permissions``: effective permissions of a scope with digest."""

from __future__ import annotations

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.ids import ScopeId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.policy.application.commands import effective_for, layer_of
from planner.modules.policy.application.composition import task_authority_from
from planner.modules.policy.application.queries import authority_view, permission_set_view
from planner.modules.policy.domain.operations import INTERACTIVE_AUTHORITY_DELETE_SCOPE
from planner.modules.policy.generated.queries import EffectivePermissions
from planner.modules.policy.generated.views import EffectivePermissionsView

__all__ = ["SPEC", "handle"]


def handle(query: EffectivePermissions, ctx: QueryContext, uow: UnitOfWork) -> EffectivePermissionsView:
    del uow
    perms = effective_for(
        ctx.config,
        profile_id=query.profile_id,
        role_layer=layer_of(query.role_layer, "role"),
        task_layer=layer_of(query.task_layer, "task"),
        interactive=query.interactive,
    )
    authority = task_authority_from(
        ctx.config,
        write_scope=None,
        delete_scope=INTERACTIVE_AUTHORITY_DELETE_SCOPE if query.interactive else (),
    )
    return EffectivePermissionsView(
        permissions=permission_set_view(perms), authority=authority_view(authority)
    )


SPEC = QuerySpec(
    name="policy.effective_permissions",
    dto=EffectivePermissions,
    result=EffectivePermissionsView,
    permission="policy.read",
    scope_of=lambda query: ScopeRef(ScopeKind.RUN, ScopeId(query.scope_id)),
    handler=handle,
)
