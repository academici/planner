"""Workspace, project, host, worker, and access CLI commands."""

from __future__ import annotations

import argparse
from typing import cast
from uuid import UUID

from planner.entrypoints.cli._context import CliContext, as_uuid
from planner.entrypoints.cli._output import kv_lines, render, render_table
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.modules.access import public as access
from planner.modules.workspace import public as workspace

from . import CommandGroup, SubParsers

__all__ = ["GROUPS"]


def _ws_list(args: argparse.Namespace, ctx: CliContext) -> int:
    view = cast(
        "workspace.ListWorkspacesView",
        ctx.client.ask(workspace.ListWorkspaces(state=args.state, after=args.after, limit=args.limit)),
    )
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: render_table(
            ctx,
            ("workspace_id", "slug", "title", "state"),
            [[str(w.workspace_id), w.slug, w.title, w.state] for w in v.items],
        ),
    )


def _ws_show(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    view = cast("workspace.WorkspaceView", ctx.client.ask(workspace.GetWorkspace(workspace_id=ws_id)))
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: kv_lines(
            ctx, [("workspace_id", v.workspace_id), ("slug", v.slug), ("title", v.title), ("state", v.state)]
        ),
        essential=lambda v: str(v.workspace_id),
    )


def _ws_create(args: argparse.Namespace, ctx: CliContext) -> int:
    res = cast(
        "workspace.CreateWorkspaceResult",
        ctx.client.dispatch(
            workspace.CreateWorkspace(slug=args.slug, title=args.title),
            idempotency_key=ctx.new_idempotency_key(),
        ),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("workspace_id", r.workspace_id)]),
        essential=lambda r: str(r.workspace_id),
    )


def _proj_list(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    view = cast(
        "workspace.ListProjectsView",
        ctx.client.ask(
            workspace.ListProjects(workspace_id=ws_id, state=args.state, after=args.after, limit=args.limit)
        ),
    )
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: render_table(
            ctx,
            ("project_id", "slug", "title", "state"),
            [[str(p.project_id), p.slug, p.title, p.state] for p in v.items],
        ),
    )


def _proj_show(args: argparse.Namespace, ctx: CliContext) -> int:
    proj_id = ctx.resolve_project(args.project)
    view = cast("workspace.ProjectView", ctx.client.ask(workspace.GetProject(project_id=proj_id)))
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: kv_lines(
            ctx,
            [
                ("project_id", v.project_id),
                ("workspace_id", v.workspace_id),
                ("slug", v.slug),
                ("title", v.title),
                ("state", v.state),
            ],
        ),
        essential=lambda v: str(v.project_id),
    )


def _proj_create(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    res = cast(
        "workspace.CreateProjectResult",
        ctx.client.dispatch(
            workspace.CreateProject(
                workspace_id=ws_id,
                slug=args.slug,
                title=args.title,
                description=args.description,
            ),
            idempotency_key=ctx.new_idempotency_key(),
        ),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("project_id", r.project_id)]),
        essential=lambda r: str(r.project_id),
    )


def _proj_use(args: argparse.Namespace, ctx: CliContext) -> int:
    proj_id = ctx.resolve_project(args.project)
    view = cast("workspace.ProjectView", ctx.client.ask(workspace.GetProject(project_id=proj_id)))
    ctx.save_context(workspace_id=str(view.workspace_id), project_id=str(view.project_id))
    return render(
        ctx,
        {"workspace_id": str(view.workspace_id), "project_id": str(view.project_id)},
        command=args.command_name,
        human=lambda d: f"active project: {d['project_id']}",
        essential=lambda d: str(d["project_id"]),
    )


def _host_register(args: argparse.Namespace, ctx: CliContext) -> int:
    cmd = workspace.RegisterHost.from_json(
        {
            "name": args.name,
            "platform": {
                "os": args.os,
                "arch": args.arch,
                "hostname": args.hostname,
            },
        }
    )
    res = cast(
        "workspace.RegisterHostResult",
        ctx.client.dispatch(cmd, idempotency_key=ctx.new_idempotency_key()),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("host_id", r.host_id)]),
        essential=lambda r: str(r.host_id),
    )


def _worker_register(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    host_id = ctx.resolve_host(args.host)
    cmd = workspace.RegisterWorker.from_json(
        {
            "workspace_id": str(ws_id),
            "host_id": str(host_id),
            "display_name": args.name,
            "capabilities": {
                "runtimes": list(args.runtime),
                "supports_sandbox": True,
                "max_concurrency": args.concurrency,
            },
        }
    )
    res = cast("workspace.RegisterWorkerResult", ctx.client.dispatch(cmd))
    ctx.redactor.register_secret(res.token_secret)
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("worker_id", r.worker_id), ("principal_id", r.principal_id)]),
        essential=lambda r: str(r.worker_id),
    )


def _whoami(args: argparse.Namespace, ctx: CliContext) -> int:
    scope_id = as_uuid(args.scope) if args.scope else None
    view = cast("access.WhoAmIView", ctx.client.ask(access.WhoAmI(scope_id=scope_id)))
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: kv_lines(
            ctx,
            [
                ("principal_id", v.principal.principal_id),
                ("kind", v.principal.kind),
                ("display_name", v.principal.display_name),
            ],
        ),
        essential=lambda v: str(v.principal.principal_id),
    )


def _principal_list(args: argparse.Namespace, ctx: CliContext) -> int:
    view = cast(
        "access.ListPrincipalsView",
        ctx.client.ask(access.ListPrincipals(kind=args.kind, after=args.after, limit=args.limit)),
    )
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: render_table(
            ctx,
            ("principal_id", "kind", "display_name", "state"),
            [[str(p.principal_id), p.kind, p.display_name, p.state] for p in v.items],
        ),
    )


def _principal_create(args: argparse.Namespace, ctx: CliContext) -> int:
    cmd = access.CreatePrincipal(kind=args.kind, display_name=args.name)
    res = cast(
        "access.CreatePrincipalResult",
        ctx.client.dispatch(cmd, idempotency_key=ctx.new_idempotency_key()),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("principal_id", r.principal_id)]),
        essential=lambda r: str(r.principal_id),
    )


def _member_grant(args: argparse.Namespace, ctx: CliContext) -> int:
    scope = ctx.resolve_scope(args.scope)
    pid = as_uuid(args.principal)
    if pid is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid principal UUID")
    cmd = access.GrantMembership(scope_id=scope.id, principal_id=pid, role=args.role)
    res = cast(
        "access.GrantMembershipResult",
        ctx.client.dispatch(cmd, idempotency_key=ctx.new_idempotency_key()),
    )
    return render(ctx, res, command=args.command_name)


def _token_create(args: argparse.Namespace, ctx: CliContext) -> int:
    pid = as_uuid(args.principal) if args.principal else None
    sid = ctx.resolve_scope(args.scope).id if args.scope else None
    cmd = access.CreateToken(
        name=args.name,
        principal_id=pid,
        scope_id=sid,
        permissions=tuple(args.permission) if args.permission else None,
    )
    res = cast("access.CreateTokenResult", ctx.client.dispatch(cmd))
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("token_id", r.token_id), ("secret", r.secret)]),
        essential=lambda r: str(r.token_id),
    )


def _token_revoke(args: argparse.Namespace, ctx: CliContext) -> int:
    tid = as_uuid(args.token_id)
    if tid is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid token UUID")
    res = cast(
        "access.RevokeTokenResult",
        ctx.client.dispatch(
            access.RevokeToken(token_id=UUID(str(tid))),
            idempotency_key=ctx.new_idempotency_key(),
        ),
    )
    return render(ctx, res, command=args.command_name)


def _register_workspace(sub: SubParsers) -> None:
    parser = sub.add_parser("workspace", help="manage workspaces")
    verbs = parser.add_subparsers(dest="ws_verb", required=True)
    p_list = verbs.add_parser("list", help="list workspaces")
    p_list.add_argument("--state", choices=("active", "suspended", "archived"), default=None)
    p_list.add_argument("--after", default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.set_defaults(run=_ws_list, command_name="workspace.list_workspaces")

    p_show = verbs.add_parser("show", help="show a workspace")
    p_show.add_argument("workspace", nargs="?", default=None)
    p_show.set_defaults(run=_ws_show, command_name="workspace.get_workspace")

    p_create = verbs.add_parser("create", help="create a workspace")
    p_create.add_argument("--slug", required=True)
    p_create.add_argument("--title", required=True)
    p_create.set_defaults(run=_ws_create, command_name="workspace.create_workspace")


def _register_project(sub: SubParsers) -> None:
    parser = sub.add_parser("project", help="manage projects")
    verbs = parser.add_subparsers(dest="proj_verb", required=True)
    p_list = verbs.add_parser("list", help="list projects")
    p_list.add_argument("--workspace", default=None)
    p_list.add_argument("--state", choices=("active", "archived"), default=None)
    p_list.add_argument("--after", default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.set_defaults(run=_proj_list, command_name="workspace.list_projects")

    p_show = verbs.add_parser("show", help="show a project")
    p_show.add_argument("project", nargs="?", default=None)
    p_show.set_defaults(run=_proj_show, command_name="workspace.get_project")

    p_create = verbs.add_parser("create", help="create a project")
    p_create.add_argument("--workspace", default=None)
    p_create.add_argument("--slug", required=True)
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--description", default="")
    p_create.set_defaults(run=_proj_create, command_name="workspace.create_project")

    p_use = verbs.add_parser("use", help="persist default project context")
    p_use.add_argument("project")
    p_use.set_defaults(run=_proj_use, command_name="project.use")


def _register_host(sub: SubParsers) -> None:
    p_host = sub.add_parser("host", help="register hosts")
    h_verbs = p_host.add_subparsers(dest="host_verb", required=True)
    h_reg = h_verbs.add_parser("register", help="register a host")
    h_reg.add_argument("--name", required=True)
    h_reg.add_argument("--os", default="linux")
    h_reg.add_argument("--arch", default="x86_64")
    h_reg.add_argument("--hostname", default="localhost")
    h_reg.set_defaults(run=_host_register, command_name="workspace.register_host")


def _register_worker(sub: SubParsers) -> None:
    p_worker = sub.add_parser("worker", help="register workers")
    w_verbs = p_worker.add_subparsers(dest="worker_verb", required=True)
    w_reg = w_verbs.add_parser("register", help="register a worker")
    w_reg.add_argument("--workspace", default=None)
    w_reg.add_argument("--host", required=True)
    w_reg.add_argument("--name", required=True)
    w_reg.add_argument("--runtime", action="append", default=["codex"])
    w_reg.add_argument("--concurrency", type=int, default=2)
    w_reg.set_defaults(run=_worker_register, command_name="workspace.register_worker")


def _register_whoami(sub: SubParsers) -> None:
    p_who = sub.add_parser("whoami", help="show authenticated principal and permissions")
    p_who.add_argument("--scope", default=None)
    p_who.set_defaults(run=_whoami, command_name="access.whoami")


def _register_principal(sub: SubParsers) -> None:
    p_prin = sub.add_parser("principal", help="manage principals")
    pr_verbs = p_prin.add_subparsers(dest="principal_verb", required=True)
    pr_list = pr_verbs.add_parser("list", help="list principals")
    pr_list.add_argument("--kind", default=None)
    pr_list.add_argument("--after", default=None)
    pr_list.add_argument("--limit", type=int, default=50)
    pr_list.set_defaults(run=_principal_list, command_name="access.list_principals")
    pr_create = pr_verbs.add_parser("create", help="create a principal")
    pr_create.add_argument("--kind", choices=("human", "service"), default="human")
    pr_create.add_argument("--name", required=True)
    pr_create.set_defaults(run=_principal_create, command_name="access.create_principal")


def _register_member(sub: SubParsers) -> None:
    p_mem = sub.add_parser("member", help="manage memberships")
    m_verbs = p_mem.add_subparsers(dest="member_verb", required=True)
    m_grant = m_verbs.add_parser("grant", help="grant role membership")
    m_grant.add_argument("--scope", default=None)
    m_grant.add_argument("--principal", required=True)
    m_grant.add_argument("--role", required=True)
    m_grant.set_defaults(run=_member_grant, command_name="access.grant_membership")


def _register_token(sub: SubParsers) -> None:
    p_tok = sub.add_parser("token", help="manage API tokens")
    t_verbs = p_tok.add_subparsers(dest="token_verb", required=True)
    t_create = t_verbs.add_parser("create", help="issue a token")
    t_create.add_argument("--name", required=True)
    t_create.add_argument("--principal", default=None)
    t_create.add_argument("--scope", default=None)
    t_create.add_argument("--permission", action="append", default=[])
    t_create.set_defaults(run=_token_create, command_name="access.create_token")
    t_rev = t_verbs.add_parser("revoke", help="revoke a token")
    t_rev.add_argument("token_id")
    t_rev.set_defaults(run=_token_revoke, command_name="access.revoke_token")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup("workspace", "manage workspaces", _register_workspace, requires_backend=True, order=20),
    CommandGroup("project", "manage projects", _register_project, requires_backend=True, order=21),
    CommandGroup("host", "register execution hosts", _register_host, requires_backend=True, order=22),
    CommandGroup("worker", "register workers", _register_worker, requires_backend=True, order=23),
    CommandGroup("whoami", "inspect current principal", _register_whoami, requires_backend=True, order=24),
    CommandGroup("principal", "manage principals", _register_principal, requires_backend=True, order=25),
    CommandGroup("member", "manage scope memberships", _register_member, requires_backend=True, order=26),
    CommandGroup("token", "manage API tokens", _register_token, requires_backend=True, order=27),
)
