"""Config, policy, knowledge, learning, exports, and events CLI commands."""

from __future__ import annotations

import argparse
import json
from typing import Any

from planner.entrypoints.cli._context import CliContext
from planner.entrypoints.cli._output import render
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.modules.exports import public as exports
from planner.modules.knowledge import public as knowledge
from planner.modules.learning import public as learning
from planner.modules.policy import public as policy
from planner.modules.settings import public as settings

from . import CommandGroup, SubParsers

__all__ = ["GROUPS"]


def _scope_payload(ctx: CliContext, raw: str | None) -> dict[str, Any]:
    scope = ctx.resolve_scope(raw)
    if scope.kind.value == "instance":
        return {"level": "instance"}
    return {"level": scope.kind.value, "scope_id": str(scope.id)}


def _config_get(args: argparse.Namespace, ctx: CliContext) -> int:
    dto = settings.GetValue.from_json({"scope": _scope_payload(ctx, args.scope), "key": args.key})
    return render(ctx, ctx.client.ask(dto), command=args.command_name)


def _config_set(args: argparse.Namespace, ctx: CliContext) -> int:
    try:
        parsed_val: object = json.loads(args.value)
    except ValueError:
        parsed_val = args.value
    dto = settings.SetValue.from_json(
        {
            "scope": _scope_payload(ctx, args.scope),
            "key": args.key,
            "value": parsed_val,
            "expected_row_version": args.version,
            "reason": args.reason,
            "confirmed": bool(ctx.assume_yes),
        }
    )
    return render(
        ctx,
        ctx.client.dispatch(dto, idempotency_key=ctx.new_idempotency_key()),
        command=args.command_name,
    )


def _policy_profiles(args: argparse.Namespace, ctx: CliContext) -> int:
    return render(ctx, ctx.client.ask(policy.ListProfiles()), command=args.command_name)


def _memory_scope(kind: str, namespace: str | None) -> dict[str, Any]:
    scope: dict[str, Any] = {"kind": kind}
    if namespace is not None:
        scope["namespace"] = namespace
    return scope


def _memory_remember(args: argparse.Namespace, ctx: CliContext) -> int:
    proj_arg: str | None = args.project
    proj_id: str | None = None
    if args.scope != "global":
        if proj_arg is not None:
            proj_id = str(ctx.resolve_project(proj_arg))
        else:
            try:
                proj_id = str(ctx.resolve_project(None))
            except ValidationFailed:
                proj_id = None
    scope_kind = args.scope or ("project" if proj_id is not None else "global")
    try:
        dto = knowledge.Remember.from_json(
            {
                "project_id": proj_id,
                "kind": args.kind,
                "body": args.content,
                "ttl_hours": args.ttl_hours,
                "source": "cli",
                "scope": _memory_scope(scope_kind, args.namespace),
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid memory payload: {exc}") from exc
    return render(
        ctx,
        ctx.client.dispatch(dto, idempotency_key=ctx.new_idempotency_key()),
        command=args.command_name,
    )


def _memory_search(args: argparse.Namespace, ctx: CliContext) -> int:
    proj_id = ctx.resolve_project(args.project)
    try:
        dto = knowledge.SearchMemory.from_json(
            {
                "project_id": str(proj_id),
                "query": args.query,
                "include_shared": bool(args.include_shared),
                "limit": args.limit,
                "scope": _memory_scope(args.scope, args.namespace),
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid memory query: {exc}") from exc
    return render(ctx, ctx.client.ask(dto), command=args.command_name)


def _lessons_list(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    dto = knowledge.ListLessons.from_json({"workspace_id": str(ws_id), "limit": args.limit})
    return render(ctx, ctx.client.ask(dto), command=args.command_name)


def _learning_list(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    dto = learning.ListCandidates.from_json({"workspace_id": str(ws_id), "limit": args.limit})
    return render(ctx, ctx.client.ask(dto), command=args.command_name)


def _export_report(args: argparse.Namespace, ctx: CliContext) -> int:
    run_id = ctx.resolve_run(args.run_id)
    dto = exports.RenderRunReport.from_json({"run_id": str(run_id)})
    return render(ctx, ctx.client.ask(dto), command=args.command_name)


def _events_tail(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    items = [
        ev.to_json() for ev in ctx.client.events(workspace_id=ws_id, after=args.after, wait_seconds=args.wait)
    ]
    return render(ctx, {"items": items}, command=args.command_name)


def _register_config(sub: SubParsers) -> None:
    p = sub.add_parser("config", help="read and update hierarchical settings")
    verbs = p.add_subparsers(dest="cfg_verb", required=True)
    g = verbs.add_parser("get", help="get a configuration value")
    g.add_argument("--scope", default=None)
    g.add_argument("key")
    g.set_defaults(run=_config_get, command_name="settings.get_value")

    s = verbs.add_parser("set", help="set a configuration value")
    s.add_argument("--scope", default=None)
    s.add_argument("--version", type=int, default=None)
    s.add_argument("--reason", default="cli update")
    s.add_argument("key")
    s.add_argument("value")
    s.set_defaults(run=_config_set, command_name="settings.set_value")


def _register_policy(sub: SubParsers) -> None:
    p = sub.add_parser("policy", help="inspect policy profiles")
    verbs = p.add_subparsers(dest="pol_verb", required=True)
    prof = verbs.add_parser("profiles", help="list policy profiles")
    prof.set_defaults(run=_policy_profiles, command_name="policy.list_profiles")


def _register_memory(sub: SubParsers) -> None:
    p = sub.add_parser("memory", help="store and search project memory")
    verbs = p.add_subparsers(dest="mem_verb", required=True)
    rem = verbs.add_parser("remember", help="store a memory entry")
    rem.add_argument("--project", default=None)
    rem.add_argument(
        "--kind",
        default="fact",
        choices=("context", "fact", "blocker", "coordination", "active_handoff", "health_probe"),
    )
    rem.add_argument("--scope", choices=("project", "namespace", "global"), default=None)
    rem.add_argument("--namespace", default=None)
    rem.add_argument("--ttl-hours", type=float, default=None)
    rem.add_argument("content")
    rem.set_defaults(run=_memory_remember, command_name="knowledge.remember")

    srch = verbs.add_parser("search", help="search memory")
    srch.add_argument("--project", default=None)
    srch.add_argument("--scope", choices=("project", "namespace", "global"), default="project")
    srch.add_argument("--namespace", default=None)
    srch.add_argument("--include-shared", action="store_true")
    srch.add_argument("--limit", type=int, default=20)
    srch.add_argument("query")
    srch.set_defaults(run=_memory_search, command_name="knowledge.search_memory")


def _register_lessons(sub: SubParsers) -> None:
    p = sub.add_parser("lessons", help="list lessons")
    verbs = p.add_subparsers(dest="les_verb", required=True)
    ls = verbs.add_parser("list", help="list lessons")
    ls.add_argument("--workspace", default=None)
    ls.add_argument("--limit", type=int, default=50)
    ls.set_defaults(run=_lessons_list, command_name="knowledge.list_lessons")


def _register_learning(sub: SubParsers) -> None:
    p = sub.add_parser("learning", help="inspect learning candidates")
    verbs = p.add_subparsers(dest="lrn_verb", required=True)
    ls = verbs.add_parser("list", help="list learning candidates")
    ls.add_argument("--workspace", default=None)
    ls.add_argument("--limit", type=int, default=50)
    ls.set_defaults(run=_learning_list, command_name="learning.list_candidates")


def _register_export(sub: SubParsers) -> None:
    p = sub.add_parser("export", help="render derived exports and run reports")
    verbs = p.add_subparsers(dest="exp_verb", required=True)
    rep = verbs.add_parser("run-report", help="render run report")
    rep.add_argument("run_id")
    rep.set_defaults(run=_export_report, command_name="exports.render_run_report")


def _register_events(sub: SubParsers) -> None:
    p = sub.add_parser("events", help="stream workspace durable events")
    p.add_argument("--workspace", default=None)
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--wait", type=float, default=0.0)
    p.set_defaults(run=_events_tail, command_name="events.stream")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup(
        "config", "manage configuration settings", _register_config, requires_backend=True, order=60
    ),
    CommandGroup("policy", "inspect policy profiles", _register_policy, requires_backend=True, order=61),
    CommandGroup("memory", "manage workspace memory", _register_memory, requires_backend=True, order=62),
    CommandGroup("lessons", "list workspace lessons", _register_lessons, requires_backend=True, order=63),
    CommandGroup(
        "learning", "inspect learning candidates", _register_learning, requires_backend=True, order=64
    ),
    CommandGroup(
        "export", "render exports and run reports", _register_export, requires_backend=True, order=65
    ),
    CommandGroup(
        "events", "stream workspace durable events", _register_events, requires_backend=True, order=66
    ),
)
