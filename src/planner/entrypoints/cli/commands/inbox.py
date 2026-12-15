"""Inbox decision and policy approval commands (``inbox list|show|answer|approve|deny``)."""

from __future__ import annotations

import argparse
from typing import Any

from planner.entrypoints.cli._context import CliContext, as_uuid
from planner.entrypoints.cli._output import kv_lines, render, render_table
from planner.kernel.actor import SYSTEM_PRINCIPAL_ID
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, ValidationFailed
from planner.kernel.ids import PrincipalId, ToolIntentId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution import public as execution
from planner.modules.policy import public as policy

from . import CommandGroup, SubParsers

__all__ = ["GROUPS"]


def _require_embedded(ctx: CliContext, operation: str) -> Any:
    if ctx.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            f"Operation {operation} requires an embedded control-plane session or server route",
            details={"operation": operation},
        )
    return ctx.app


def _list(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded(ctx, "execution.list_decision_requests")
    meta = RequestMeta(ctx.request_id, Surface.CLI, None, app.clock.now())
    with app.uow_factory(meta, readonly=True) as uow:
        if args.run_ref:
            run_id = ctx.resolve_run(args.run_ref)
            items = uow.repo(execution.InboxRepository).list_open_for_run(run_id)
        else:
            proj_id = ctx.resolve_project(args.project)
            runs = uow.repo(execution.RunRepository).list_active_for_project(proj_id)
            items = tuple(
                req for run in runs for req in uow.repo(execution.InboxRepository).list_open_for_run(run.id)
            )
    rows = [
        {"request_id": str(r.id), "run_id": str(r.run_id), "status": r.status.value, "prompt": r.prompt}
        for r in items
    ]
    return render(
        ctx,
        {"items": rows},
        command=args.command_name,
        human=lambda d: render_table(
            ctx,
            ("request_id", "run_id", "status", "prompt"),
            [
                [str(r["request_id"]), str(r["run_id"]), str(r["status"]), str(r["prompt"])[:60]]
                for r in d["items"]
            ],
        ),
    )


def _show(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded(ctx, "execution.get_decision_request")
    req_id = as_uuid(args.request_id)
    if req_id is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid decision request UUID")
    meta = RequestMeta(ctx.request_id, Surface.CLI, None, app.clock.now())
    with app.uow_factory(meta, readonly=True) as uow:
        req = uow.repo(execution.InboxRepository).get_request(req_id)
    payload = {
        "request_id": str(req.id),
        "run_id": str(req.run_id),
        "status": req.status.value,
        "prompt": req.prompt,
        "options": list(req.options),
    }
    return render(
        ctx,
        payload,
        command=args.command_name,
        human=lambda d: kv_lines(ctx, [("request_id", d["request_id"]), ("status", d["status"])]),
        essential=lambda d: str(d["request_id"]),
    )


def _answer(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded(ctx, "execution.answer_decision_request")
    req_id = as_uuid(args.request_id)
    if req_id is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid decision request UUID")
    meta = RequestMeta(ctx.request_id, Surface.CLI, ctx.new_idempotency_key(), app.clock.now())
    with app.uow_factory(meta, readonly=False) as uow:
        req, ans = execution.answer_decision_request(
            uow,
            request_id=req_id,
            answered_by=PrincipalId(SYSTEM_PRINCIPAL_ID),
            chosen_option=args.option,
            rationale=args.rationale,
            ids=app.ids,
            now=app.clock.now(),
        )
        uow.commit()
    return render(
        ctx,
        {"request_id": str(req.id), "answer_id": str(ans.id), "status": req.status.value},
        command=args.command_name,
        essential=lambda d: str(d["answer_id"]),
    )


def _intent_verdict(args: argparse.Namespace, ctx: CliContext) -> int:
    intent_id = as_uuid(args.intent_id)
    if intent_id is None:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid intent UUID")
    expected_version = args.version
    args_digest = args.args_digest
    if expected_version is None or (args.verb == "approve" and args_digest is None):
        intent_view: Any = ctx.client.ask(policy.GetIntent(intent_id=ToolIntentId(intent_id)))
        if expected_version is None:
            expected_version = int(intent_view.row_version)
        if args_digest is None:
            args_digest = str(intent_view.args_digest)
    if args.verb == "approve":
        cmd: object = policy.ApproveIntent(
            intent_id=ToolIntentId(intent_id),
            expected_row_version=int(expected_version),
            args_digest=str(args_digest),
            reason=args.reason,
        )
    else:
        cmd = policy.DenyIntent(
            intent_id=ToolIntentId(intent_id),
            expected_row_version=int(expected_version),
            reason=args.reason,
        )
    res = ctx.client.dispatch(cmd, idempotency_key=ctx.new_idempotency_key())
    return render(ctx, res, command=args.command_name)


def register(sub: SubParsers) -> None:
    parser = sub.add_parser("inbox", help="inspect and answer decision requests and policy approvals")
    verbs = parser.add_subparsers(dest="verb", required=True)

    p_list = verbs.add_parser("list", help="list open decision requests")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--run", dest="run_ref", default=None)
    p_list.set_defaults(run=_list, command_name="execution.list_decision_requests")

    p_show = verbs.add_parser("show", help="show a decision request")
    p_show.add_argument("request_id")
    p_show.set_defaults(run=_show, command_name="execution.get_decision_request")

    p_ans = verbs.add_parser("answer", help="answer a decision request")
    p_ans.add_argument("request_id")
    p_ans.add_argument("--option", required=True)
    p_ans.add_argument("--rationale", default="cli answer")
    p_ans.set_defaults(run=_answer, command_name="execution.answer_decision_request")

    for verb in ("approve", "deny"):
        p_int = verbs.add_parser(verb, help=f"{verb} a proposed policy intent")
        p_int.add_argument("intent_id")
        p_int.add_argument("--version", type=int, default=None)
        p_int.add_argument("--args-digest", default=None)
        p_int.add_argument("--reason", default=f"cli {verb}")
        p_int.set_defaults(run=_intent_verdict, command_name=f"policy.{verb}_intent")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup(
        "inbox",
        "manage decision requests and approvals",
        register,
        requires_backend=True,
        order=35,
    ),
)
