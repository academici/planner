"""Plan, draft, revision, and profile selection commands (``plan``, ``use``)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from planner.entrypoints.cli._context import CliContext, CliSession
from planner.entrypoints.cli._output import kv_lines, render, render_table
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.modules.planning import public as planning
from planner.platform.config.sources.bootstrap import cli_state_path, save_selection

from . import CommandGroup, SubParsers

__all__ = ["GROUPS", "register_plan", "register_use"]


def _load_json_arg(file_path: str) -> dict[str, Any]:
    raw_text = Path(file_path).read_text(encoding="utf-8")
    parsed: object = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "JSON file must contain an object")
    return cast("dict[str, Any]", parsed)


def _plan_list(args: argparse.Namespace, ctx: CliContext) -> int:
    project_id = ctx.resolve_project(args.project)
    view = cast(
        "planning.PlansView",
        ctx.client.ask(
            planning.ListPlans(
                project_id=project_id,
                state=args.state,
                purpose=args.purpose,
                after=args.after,
                limit=args.limit,
            )
        ),
    )

    def human(res: planning.PlansView) -> list[str]:
        rows = [
            [str(p.plan_id), p.title, p.lifecycle_state, str(p.current_revision_id or "-")] for p in res.items
        ]
        return render_table(ctx, ("plan_id", "title", "state", "revision"), rows)

    return render(ctx, view, command=args.command_name, human=human)


def _plan_show(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    view = cast("planning.PlanView", ctx.client.ask(planning.GetPlan(plan_id=plan_id)))
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: kv_lines(
            ctx,
            [
                ("plan_id", v.plan_id),
                ("title", v.title),
                ("state", v.lifecycle_state),
                ("row_version", v.row_version),
                ("current_revision_id", v.current_revision_id or "-"),
            ],
        ),
        essential=lambda v: str(v.plan_id),
    )


def _plan_create(args: argparse.Namespace, ctx: CliContext) -> int:
    project_id = ctx.resolve_project(args.project)
    cmd = planning.CreatePlan(
        project_id=project_id,
        title=args.title,
        template_key=args.template,
    )
    res = cast(
        "planning.CreatePlanResult",
        ctx.client.dispatch(cmd, idempotency_key=ctx.new_idempotency_key()),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("plan_id", r.plan_id), ("draft_id", r.draft_id or "-")]),
        essential=lambda r: str(r.plan_id),
    )


def _plan_archive(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    res = cast(
        "planning.ArchivePlanResult",
        ctx.client.dispatch(
            planning.ArchivePlan(plan_id=plan_id, expected_row_version=args.version),
            idempotency_key=ctx.new_idempotency_key(),
        ),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("plan_id", r.plan_id), ("state", "archived")]),
        essential=lambda r: str(r.plan_id),
    )


def _draft_open(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    res = cast(
        "planning.OpenDraftResult",
        ctx.client.dispatch(
            planning.OpenDraft(plan_id=plan_id, base=args.base),
            idempotency_key=ctx.new_idempotency_key(),
        ),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("draft_id", r.draft_id), ("edit_version", r.edit_version)]),
        essential=lambda r: str(r.draft_id),
    )


def _draft_show(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    draft_id = ctx.resolve_draft(plan_id, args.draft)
    view = cast("planning.DraftView", ctx.client.ask(planning.GetDraft(plan_id=plan_id, draft_id=draft_id)))
    return render(
        ctx,
        view,
        command=args.command_name,
        human=lambda v: kv_lines(
            ctx,
            [
                ("draft_id", v.draft_id),
                ("edit_version", v.edit_version),
                ("document_digest", v.document_digest),
            ],
        ),
        essential=lambda v: str(v.draft_id),
    )


def _draft_save(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    draft_id = ctx.resolve_draft(plan_id, args.draft)
    payload = _load_json_arg(args.file)
    version = args.version
    if version is None:
        current = cast(
            "planning.DraftView",
            ctx.client.ask(planning.GetDraft(plan_id=plan_id, draft_id=draft_id)),
        )
        version = current.edit_version
    if args.patch:
        cmd = planning.SaveDraft(
            plan_id=plan_id,
            draft_id=draft_id,
            expected_edit_version=version,
            merge_patch=payload,
        )
    else:
        try:
            cmd = planning.SaveDraft.from_json(
                {
                    "plan_id": str(plan_id),
                    "draft_id": str(draft_id),
                    "expected_edit_version": version,
                    "document": payload,
                }
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid draft document: {exc}") from exc
    res = cast(
        "planning.SaveDraftResult",
        ctx.client.dispatch(cmd, idempotency_key=ctx.new_idempotency_key()),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("draft_id", r.draft_id), ("edit_version", r.edit_version)]),
        essential=lambda r: str(r.edit_version),
    )


def _draft_publish(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    draft_id = ctx.resolve_draft(plan_id, args.draft)
    draft = cast(
        "planning.DraftView",
        ctx.client.ask(planning.GetDraft(plan_id=plan_id, draft_id=draft_id)),
    )
    version = args.version if args.version is not None else draft.edit_version
    digest = str(args.digest) if args.digest is not None else draft.document_digest
    res = cast(
        "planning.PublishRevisionResult",
        ctx.client.dispatch(
            planning.PublishRevision(
                plan_id=plan_id,
                draft_id=draft_id,
                expected_edit_version=version,
                expected_content_digest=digest,
                reason=args.reason,
            ),
            idempotency_key=ctx.new_idempotency_key(),
        ),
    )
    return render(
        ctx,
        res,
        command=args.command_name,
        human=lambda r: kv_lines(ctx, [("revision_id", r.revision_id), ("revision_no", r.revision_no)]),
        essential=lambda r: str(r.revision_id),
    )


def _plan_revisions(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    view = ctx.client.ask(planning.ListRevisions(plan_id=plan_id, limit=args.limit))
    return render(ctx, view, command=args.command_name)


def _plan_export(args: argparse.Namespace, ctx: CliContext) -> int:
    plan_id = ctx.resolve_plan(args.plan)
    rev_id: UUID | None = None
    if args.revision is not None:
        rev_id = ctx.resolve_revision(plan_id, args.revision)
    res = ctx.client.ask(planning.ExportSpecification(plan_id=plan_id, revision_id=rev_id))
    return render(ctx, res, command=args.command_name)


def _use(args: argparse.Namespace, ctx: CliContext) -> int:
    if not isinstance(ctx, CliSession):
        raise TypeError("use requires CliSession")
    catalog = ctx.profile_catalog()
    if args.name not in catalog.names:
        raise ValidationFailed(
            ErrorCode.INSTANCE_UNKNOWN,
            f"Unknown instance profile {args.name!r}",
            details={"name": args.name, "known": list(catalog.names)},
        )
    directory = None if args.global_scope else (Path(args.dir) if args.dir else Path.cwd())
    state_file = cli_state_path(ctx.environ, ctx.home)
    save_selection(state_file, name=args.name, directory=directory)
    payload = {
        "instance": args.name,
        "scope": "global" if directory is None else str(directory.resolve()),
    }
    return render(
        ctx,
        payload,
        command=args.command_name,
        human=lambda p: f"selected instance {p['instance']} ({p['scope']})",
        essential=lambda p: str(p["instance"]),
    )


def register_plan(sub: SubParsers) -> None:
    parser = sub.add_parser("plan", help="manage plans, drafts, and published revisions")
    verbs = parser.add_subparsers(dest="plan_verb", required=True)

    p_list = verbs.add_parser("list", help="list plans in a project")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--state", choices=("active", "archived", "all"), default="active")
    p_list.add_argument("--purpose", choices=("standard", "review_requests", "all"), default="all")
    p_list.add_argument("--after", default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.set_defaults(run=_plan_list, command_name="planning.list_plans")

    p_show = verbs.add_parser("show", help="show a plan")
    p_show.add_argument("plan")
    p_show.set_defaults(run=_plan_show, command_name="planning.get_plan")

    p_create = verbs.add_parser("create", help="create a new plan")
    p_create.add_argument("--project", default=None)
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--template", default=None)
    p_create.set_defaults(run=_plan_create, command_name="planning.create_plan")

    p_arch = verbs.add_parser("archive", help="archive a plan")
    p_arch.add_argument("plan")
    p_arch.add_argument("--version", type=int, default=None)
    p_arch.set_defaults(run=_plan_archive, command_name="planning.archive_plan")

    p_rev = verbs.add_parser("revisions", help="list revisions of a plan")
    p_rev.add_argument("plan")
    p_rev.add_argument("--limit", type=int, default=50)
    p_rev.set_defaults(run=_plan_revisions, command_name="planning.list_revisions")

    p_exp = verbs.add_parser("export", help="export a plan specification")
    p_exp.add_argument("plan")
    p_exp.add_argument("--revision", default=None)
    p_exp.set_defaults(run=_plan_export, command_name="planning.export_specification")

    p_draft = verbs.add_parser("draft", help="open, edit, and publish plan drafts")
    draft_verbs = p_draft.add_subparsers(dest="draft_verb", required=True)

    d_open = draft_verbs.add_parser("open", help="open a new draft")
    d_open.add_argument("plan")
    d_open.add_argument("--base", choices=("current", "empty"), default="current")
    d_open.set_defaults(run=_draft_open, command_name="planning.open_draft")

    d_show = draft_verbs.add_parser("show", help="show a draft")
    d_show.add_argument("plan")
    d_show.add_argument("draft")
    d_show.set_defaults(run=_draft_show, command_name="planning.get_draft")

    d_save = draft_verbs.add_parser("save", help="save or patch a draft from a JSON file")
    d_save.add_argument("plan")
    d_save.add_argument("draft")
    d_save.add_argument("--file", required=True)
    d_save.add_argument("--version", type=int, default=None)
    d_save.add_argument("--patch", action="store_true")
    d_save.set_defaults(run=_draft_save, command_name="planning.save_draft")

    d_pub = draft_verbs.add_parser("publish", help="publish a draft into an immutable revision")
    d_pub.add_argument("plan")
    d_pub.add_argument("draft")
    d_pub.add_argument("--version", type=int, default=None)
    d_pub.add_argument("--digest", default=None)
    d_pub.add_argument("--reason", default="cli publish")
    d_pub.set_defaults(run=_draft_publish, command_name="planning.publish_revision")


def register_use(sub: SubParsers) -> None:
    parser = sub.add_parser("use", help="select active instance profile globally or for a checkout")
    parser.add_argument("name")
    parser.add_argument("--dir", default=None)
    parser.add_argument("--global", dest="global_scope", action="store_true")
    parser.set_defaults(run=_use, command_name="cli.use")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup(
        "plan", "manage plans, drafts, and revisions", register_plan, requires_backend=True, order=10
    ),
    CommandGroup("use", "select active instance profile", register_use, requires_backend=False, order=12),
)
