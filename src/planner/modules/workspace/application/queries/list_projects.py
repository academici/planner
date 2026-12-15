"""``workspace.list_projects`` (workspace §8)."""

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.ids import ScopeId, WorkspaceId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.workspace.application.views import project_summary
from planner.modules.workspace.domain.project import ProjectState
from planner.modules.workspace.generated.queries import ListProjects
from planner.modules.workspace.generated.views import ListProjectsView
from planner.modules.workspace.ports import ProjectRepository, WorkspaceRepository

__all__ = ["SPEC", "handle"]


def handle(query: ListProjects, ctx: QueryContext, uow: UnitOfWork) -> ListProjectsView:
    del ctx
    workspace = uow.repo(WorkspaceRepository).get(WorkspaceId(query.workspace_id))
    state = None if query.state is None else ProjectState(query.state)
    page = uow.repo(ProjectRepository).list(workspace.id, state=state, after=query.after, limit=query.limit)
    return ListProjectsView(items=tuple(project_summary(item) for item in page.items), next=page.next)


SPEC = QuerySpec(
    name="workspace.list_projects",
    dto=ListProjects,
    result=ListProjectsView,
    permission="workspace.read",
    scope_of=lambda query: ScopeRef(ScopeKind.WORKSPACE, ScopeId(query.workspace_id)),
    handler=handle,
)
