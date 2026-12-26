"""Direct one-off delegation through ``orch`` without creating a plan (``do``, ``ask``, ``orch``)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import cast

from planner.entrypoints.cli._context import CliContext, CliSession
from planner.entrypoints.cli._output import kv_lines, render
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import BackendUnavailable, ValidationFailed
from planner.orch_compat import (
    OrchArtifactBundle,
    default_state_dir,
    detect_orch_compatibility,
    ensure_orch,
    resolve_orch_cli,
    run_orch_direct,
)

from . import CommandGroup, SubParsers

__all__ = ["GROUPS"]


def _state_dir(ctx: CliContext) -> Path:
    if ctx.bootstrap_config is not None:
        return ctx.bootstrap_config.state_dir
    if isinstance(ctx, CliSession):
        return default_state_dir(ctx.environ, ctx.home)
    return default_state_dir()


def _build_orch_args(args: argparse.Namespace, subcmd: str) -> list[str]:
    orch_args: list[str] = [subcmd]
    for flag, attr in (
        ("--slot", "slot"),
        ("--provider", "provider"),
        ("--model", "model"),
        ("--effort", "effort"),
        ("--cwd", "cwd"),
    ):
        if value := getattr(args, attr, None):
            orch_args.extend([flag, value])
    if subcmd == "do":
        gate = getattr(args, "gate", None)
        gate_shell = bool(getattr(args, "gate_shell", False))
        max_gate_retries = getattr(args, "max_gate_retries", None)
        if gate_shell and not gate:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "--gate-shell requires --gate")
        if max_gate_retries is not None and max_gate_retries < 0:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "--max-gate-retries must be non-negative")
        if gate:
            orch_args.extend(["--gate", gate])
        if gate_shell:
            orch_args.append("--gate-shell")
        if max_gate_retries is not None:
            orch_args.extend(["--max-gate-retries", str(max_gate_retries)])
        if getattr(args, "allow_fresh_retry", False):
            orch_args.append("--allow-fresh-retry")
        if getattr(args, "worktree", False):
            orch_args.append("--worktree")
    if str(args.prompt).startswith("-"):
        orch_args.append("--")
    orch_args.append(args.prompt)
    return orch_args


def _delegate_orch(args: argparse.Namespace, ctx: CliContext, subcmd: str) -> int:
    state_dir = _state_dir(ctx)
    env = ctx.environ if isinstance(ctx, CliSession) else None
    orch_args = _build_orch_args(args, subcmd)

    if args.dry_run:
        resolved = resolve_orch_cli(state_dir=state_dir, env=env)
        payload = {
            "delegated_via": "orch",
            "plan_created": False,
            "cli_path": str(resolved.path),
            "cli_version": resolved.version,
            "argv": [str(resolved.path), *orch_args],
        }
        return render(
            ctx,
            payload,
            command=args.command_name,
            human=lambda d: kv_lines(ctx, [("cli", d["cli_path"]), ("argv", d["argv"])]),
        )

    exec_res = run_orch_direct(
        orch_args,
        state_dir=state_dir,
        cwd=Path(args.cwd) if args.cwd else None,
        env=env,
    )
    if exec_res.exit_code != 0 and not ctx.json and exec_res.stderr:
        ctx.stderr.write(ctx.redactor.text(exec_res.stderr))
    payload = {
        "delegated_via": "orch",
        "plan_created": False,
        "cli_path": str(exec_res.cli_path),
        "cli_version": exec_res.cli_version,
        "exit_code": exec_res.exit_code,
        "stdout": exec_res.stdout,
        "stderr": exec_res.stderr,
    }
    return render(
        ctx,
        payload,
        command=args.command_name,
        human=lambda d: str(d["stdout"]).rstrip("\n") if d["stdout"] else f"orch exited {d['exit_code']}",
        essential=lambda d: str(d["stdout"]).strip(),
        exit_code=exec_res.exit_code,
    )


def _do_cmd(args: argparse.Namespace, ctx: CliContext) -> int:
    return _delegate_orch(args, ctx, "do")


def _ask_cmd(args: argparse.Namespace, ctx: CliContext) -> int:
    return _delegate_orch(args, ctx, "ask")


def _orch_status(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.environ if isinstance(ctx, CliSession) else None
    report = detect_orch_compatibility(state_dir=_state_dir(ctx), env=env)
    payload = {
        "matrix_case": report.matrix_case,
        "effective_mode": report.effective_mode,
        "required_spec": report.required_spec,
        "external_cli": (
            {"path": str(report.external_cli.path), "version": report.external_cli.version}
            if report.external_cli
            else None
        ),
        "isolated_cli": (
            {"path": str(report.isolated_cli.path), "version": report.isolated_cli.version}
            if report.isolated_cli
            else None
        ),
        "active_cli_version": report.active_cli_version,
        "active_wheel_version": report.active_wheel_version,
        "network_used": report.network_used,
    }
    return render(ctx, payload, command=args.command_name)


def _orch_install(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.environ if isinstance(ctx, CliSession) else None
    bundle = None
    if args.source_cli or args.source_wheel:
        cli_path = Path(args.source_cli) if args.source_cli else None
        wheel_path = Path(args.source_wheel) if args.source_wheel else None
        if not args.version:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID, "--version is required with local artifact paths"
            )
        bundle = OrchArtifactBundle(version=args.version, cli_binary=cli_path, wheel_source=wheel_path)
    result = ensure_orch(
        state_dir=_state_dir(ctx),
        bin_dir=Path(args.bin_dir) if args.bin_dir else None,
        python_site_dir=Path(args.site_dir) if args.site_dir else None,
        bundle=bundle,
        allow_network=bool(args.allow_network),
        env=env,
    )
    payload = {
        "action": result.action,
        "matrix_case": result.report.matrix_case,
        "effective_mode": result.report.effective_mode,
        "installed_cli_path": str(result.installed_cli_path) if result.installed_cli_path else None,
        "installed_wheel_dir": str(result.installed_wheel_dir) if result.installed_wheel_dir else None,
        "external_cli_untouched": result.external_cli_untouched,
        "network_used": result.network_used,
    }
    return render(ctx, payload, command=args.command_name)


def _orch_run(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.environ if isinstance(ctx, CliSession) else None
    forwarded = cast("list[str]", args.orch_args)
    if not forwarded:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Pass arguments after `planner orch exec -- ...`")
    try:
        res = run_orch_direct(forwarded, state_dir=_state_dir(ctx), env=env)
    except OSError as exc:
        raise BackendUnavailable(ErrorCode.BACKEND_UNAVAILABLE, "Failed running orch") from exc
    return render(
        ctx,
        {
            "delegated_via": "orch",
            "plan_created": False,
            "cli_path": str(res.cli_path),
            "cli_version": res.cli_version,
            "exit_code": res.exit_code,
            "stdout": res.stdout,
            "stderr": res.stderr,
        },
        command=args.command_name,
        human=lambda d: str(d["stdout"]).rstrip("\n"),
        exit_code=res.exit_code,
    )


def _register_do(sub: SubParsers) -> None:
    parser = sub.add_parser("do", help="delegate a one-off writable task directly to orch without a plan")
    parser.add_argument("prompt")
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--slot", default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh"), default=None)
    parser.add_argument("--gate", default=None)
    parser.add_argument("--gate-shell", action="store_true")
    parser.add_argument("--max-gate-retries", type=int, default=None)
    parser.add_argument("--allow-fresh-retry", action="store_true")
    parser.add_argument("--worktree", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.set_defaults(run=_do_cmd, command_name="orch.do")


def _register_ask(sub: SubParsers) -> None:
    parser = sub.add_parser("ask", help="delegate a one-off read-only prompt directly to orch without a plan")
    parser.add_argument("prompt")
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--slot", default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh"), default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.set_defaults(run=_ask_cmd, command_name="orch.ask")


def _register_orch(sub: SubParsers) -> None:
    parser = sub.add_parser("orch", help="inspect, install, or invoke planner's compatible orch runtime")
    verbs = parser.add_subparsers(dest="verb", required=True)

    p_status = verbs.add_parser("status", help="show orch compatibility matrix status (offline)")
    p_status.set_defaults(run=_orch_status, command_name="orch.status")

    p_inst = verbs.add_parser("install", help="explicitly install or isolate compatible orch artifacts")
    p_inst.add_argument("--source-cli", default=None)
    p_inst.add_argument("--source-wheel", default=None)
    p_inst.add_argument("--version", default=None)
    p_inst.add_argument("--bin-dir", default=None)
    p_inst.add_argument("--site-dir", default=None)
    p_inst.add_argument("--allow-network", action="store_true")
    p_inst.set_defaults(run=_orch_install, command_name="orch.install")

    p_exec = verbs.add_parser("exec", help="run an orch subcommand directly without a plan")
    p_exec.add_argument("orch_args", nargs=argparse.REMAINDER)
    p_exec.set_defaults(run=_orch_run, command_name="orch.exec")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup(
        "do", "one-off direct task delegation via orch", _register_do, requires_backend=False, order=55
    ),
    CommandGroup("ask", "one-off read-only query via orch", _register_ask, requires_backend=False, order=56),
    CommandGroup(
        "orch", "manage and invoke compatible orch", _register_orch, requires_backend=False, order=57
    ),
)
