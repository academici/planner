"""``workspace.archive_project`` (workspace §7, §5.4): close the project to new admissions, keep its data."""

from planner.application_bus.context import CommandContext
from planner.application_bus.registry import CommandSpec, IdempotencyMode
from planner.kernel.ids import ProjectId, ScopeId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.kernel.versions import ExpectedVersion, check_expected
from planner.modules.workspace.application.events import ProjectArchived
from planner.modules.workspace.domain import project as project_rules
from planner.modules.workspace.generated.commands import ArchiveProject
from planner.modules.workspace.generated.results import ArchiveProjectResult
from planner.modules.workspace.ports import ProjectRepository

__all__ = ["SPEC", "handle"]


def handle(cmd: ArchiveProject, ctx: CommandContext, uow: UnitOfWork) -> ArchiveProjectResult:
    del ctx
    projects = uow.repo(ProjectRepository)
    project = projects.get(ProjectId(cmd.project_id))
    check_expected(project.row_version, ExpectedVersion(cmd.expected_row_version))
    archived = project_rules.archive(project)
    if archived is not project:  # a repeated archive changes nothing and records nothing
        projects.save(archived, expected_version=project.row_version)
        uow.record(ProjectArchived(archived.id, archived.workspace_id, cmd.reason))
    return ArchiveProjectResult(
        project_id=archived.id, state=archived.state.value, row_version=archived.row_version
    )


SPEC = CommandSpec(
    name="workspace.archive_project",
    dto=ArchiveProject,
    result=ArchiveProjectResult,
    permission="project.manage",
    scope_of=lambda cmd: ScopeRef(ScopeKind.PROJECT, ScopeId(cmd.project_id)),
    idempotency=IdempotencyMode.OPTIONAL,
    handler=handle,
)
