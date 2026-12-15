"""``workspace.create_workspace`` (workspace §7): a workspace with its scope and its first owner."""

from planner.application_bus.context import CommandContext
from planner.application_bus.registry import CommandSpec, IdempotencyMode
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict
from planner.kernel.ids import ScopeId, WorkspaceId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.public import Role, grant_initial_membership
from planner.modules.workspace.application.events import WorkspaceCreated
from planner.modules.workspace.domain import workspace as workspace_rules
from planner.modules.workspace.domain.slug import Slug
from planner.modules.workspace.generated.commands import CreateWorkspace
from planner.modules.workspace.generated.results import CreateWorkspaceResult
from planner.modules.workspace.ports import WorkspaceRepository

__all__ = ["SPEC", "handle"]


def handle(cmd: CreateWorkspace, ctx: CommandContext, uow: UnitOfWork) -> CreateWorkspaceResult:
    workspaces = uow.repo(WorkspaceRepository)
    slug = Slug(cmd.slug)
    if workspaces.find_by_slug(slug) is not None:
        raise Conflict(ErrorCode.ALREADY_EXISTS, "workspace slug already used", details={"slug": slug.value})
    now = ctx.clock.now()
    workspace = workspace_rules.new_workspace(
        workspace_id=WorkspaceId(ctx.ids.new_id()), slug=slug, title=cmd.title, now=now
    )
    uow.repo(ScopeRegistry).create(
        ScopeId(workspace.id), ScopeKind.WORKSPACE, parent=ctx.scope.id, workspace_id=workspace.id
    )
    workspaces.add(workspace)
    grant_initial_membership(
        uow, scope_id=ScopeId(workspace.id), principal_id=ctx.actor.principal_id, role=Role.OWNER, now=now
    )
    uow.record(WorkspaceCreated(workspace.id, workspace.slug, workspace.title))
    return CreateWorkspaceResult(
        workspace_id=workspace.id, slug=workspace.slug.value, row_version=workspace.row_version
    )


SPEC = CommandSpec(
    name="workspace.create_workspace",
    dto=CreateWorkspace,
    result=CreateWorkspaceResult,
    permission="workspace.create",
    scope_of=None,
    idempotency=IdempotencyMode.OPTIONAL,
    handler=handle,
)
