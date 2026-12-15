"""Workspace classification ceilings from live memberships, never actor-cached roles."""

from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.clock import Clock
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden
from planner.kernel.ids import ScopeId, WorkspaceId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.application.authorizer import RbacAuthorizer
from planner.modules.access.domain.roles import ROLE_CLASSIFICATION_CEILINGS, ROLE_RANK, Role
from planner.modules.access.ports import MembershipRepository


def workspace_ceiling(
    uow: UnitOfWork,
    actor: Actor,
    workspace_id: WorkspaceId,
    *,
    clock: Clock,
) -> str:
    RbacAuthorizer(clock).admit(uow, actor)
    if actor.kind is PrincipalKind.WORKER:
        raise Forbidden(ErrorCode.FORBIDDEN, "workers use the active run classification ceiling")
    chain = uow.repo(ScopeRegistry).ancestors(ScopeId(workspace_id))
    if not chain or chain[-1].kind is not ScopeKind.WORKSPACE:
        raise Forbidden(ErrorCode.FORBIDDEN, "workspace classification scope is unavailable")
    memberships = uow.repo(MembershipRepository).for_principal(actor.principal_id, [s.id for s in chain])
    roles = [Role(m.role) for m in memberships if m.role in ROLE_CLASSIFICATION_CEILINGS]
    if not roles:
        raise Forbidden(ErrorCode.FORBIDDEN, "a workspace role is required for research")
    return ROLE_CLASSIFICATION_CEILINGS[max(roles, key=ROLE_RANK.__getitem__)]
