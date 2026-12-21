"""Explicit offline research commands. Only read resources on demand."""

from __future__ import annotations

import argparse
from pathlib import Path

from planner.entrypoints.cli._context import CliContext
from planner.entrypoints.cli._output import render
from planner.modules.extensions.public import builtin_resources_root

from . import CommandGroup, SubParsers


def _show(args: argparse.Namespace, ctx: CliContext) -> int:
    skill = builtin_resources_root() / "skills" / "research"
    resource = (
        skill / "assets" / "prompt.md"
        if args.action == "template"
        else skill / "references" / "DEEP-RESEARCH-PROMPT-GUIDELINE.md"
    )
    markdown = resource.read_text(encoding="utf-8").rstrip("\n")
    return render(ctx, {"markdown": markdown}, command=args.command_name, human=lambda data: data["markdown"])


def _check(args: argparse.Namespace, ctx: CliContext) -> int:
    from planner.entrypoints.cli._research_check import check_documents

    result = check_documents(args.path, report=args.report, against=args.against)
    return render(
        ctx,
        result,
        command=args.command_name,
        human=lambda data: [
            f"OK · {len(data.files)} {data.kind} documents",
            *(f"  {name}" for name in data.files),
            *([] if args.report else [f"Decision IDs: {', '.join(data.decisions)}"]),
        ],
    )


def register(sub: SubParsers) -> None:
    group = sub.add_parser("research", help="Prepare and check Markdown research briefs offline")
    actions = group.add_subparsers(dest="action", required=True)
    for name in ("guide", "template"):
        show = actions.add_parser(name, help=f"Print the built-in research {name}")
        show.set_defaults(run=_show, command_name=f"research {name}")
    check = actions.add_parser("check", help="Check a prompt or a directory of numbered prompts")
    check.add_argument("path", type=Path, help="Local Markdown file or directory")
    check.add_argument("--report", action="store_true", help="Check returned Markdown reports instead")
    check.add_argument("--against", type=Path, help="Compare report headings to a prompt or prompt directory")
    check.set_defaults(run=_check, command_name="research check")


GROUPS = (CommandGroup("research", "Offline research materials", register, requires_backend=False),)
