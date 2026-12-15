"""``workspace.resolve_checkout`` (workspace §8): where a mount of a project lies on a host."""

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed
from planner.kernel.ids import HostId, ProjectId, ScopeId
from planner.kernel.ports_uow import Surface, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.workspace.application.guards import stale_after_days
from planner.modules.workspace.application.locations import resolve_location
from planner.modules.workspace.domain.checkout_binding import checkout_id_from_locator
from planner.modules.workspace.generated.queries import ResolveCheckout
from planner.modules.workspace.generated.views import CheckoutLocationView

__all__ = ["SPEC", "handle"]


def handle(query: ResolveCheckout, ctx: QueryContext, uow: UnitOfWork) -> CheckoutLocationView:
    result = resolve_location(
        uow,
        ProjectId(query.project_id),
        query.mount_name,
        HostId(query.host_id),
        now=ctx.clock.now(),
        stale_days=stale_after_days(ctx),
    )
    if ctx.meta.surface is Surface.API and checkout_id_from_locator(result.local_locator) is None:
        raise PreconditionFailed(ErrorCode.CHECKOUT_UNBOUND, "Checkout requires a machine binding")
    return result


SPEC = QuerySpec(
    name="workspace.resolve_checkout",
    dto=ResolveCheckout,
    result=CheckoutLocationView,
    permission="checkout.read_locator",
    scope_of=lambda query: ScopeRef(ScopeKind.PROJECT, ScopeId(query.project_id)),
    handler=handle,
)
