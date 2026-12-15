"""Planner diagnostics command (``planner doctor``), including ``orch`` compatibility matrix."""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
from typing import cast

from planner.entrypoints.cli._context import CliContext, CliSession
from planner.entrypoints.cli._http_client import open_http_client
from planner.entrypoints.cli._output import render, render_table
from planner.entrypoints.cli._profiles import verified_config
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed
from planner.modules.access.public import WhoAmI, WhoAmIView
from planner.orch_compat import default_state_dir, detect_orch_compatibility
from planner.platform.generated.queries import Doctor
from planner.platform.generated.results import DoctorResult

from . import CommandGroup, SubParsers

__all__ = ["GROUPS", "register"]


def _doctor(args: argparse.Namespace, ctx: CliContext) -> int:
    if not isinstance(ctx, CliSession):
        raise TypeError("doctor requires CliSession")

    state_dir = default_state_dir(ctx.environ, ctx.home)
    checks: list[dict[str, object]] = []
    bootstrap_cfg = ctx.bootstrap_config

    if bootstrap_cfg is None and not args.offline:
        try:
            catalog = ctx.profile_catalog()
            name = catalog.select(ctx.options.instance, Path.cwd())
            bootstrap_cfg = verified_config(
                catalog.config(name), name, ctx.environ, ctx.redactor.register_secret
            )
            state_dir = bootstrap_cfg.state_dir
        except PreconditionFailed as exc:
            if exc.code is not ErrorCode.BOOTSTRAP_MISSING:
                raise
            checks.append(
                {
                    "check_id": "bootstrap.config",
                    "level": "warn",
                    "detail": "no bootstrap configuration found (standalone/offline mode)",
                }
            )

    orch_report = detect_orch_compatibility(state_dir=state_dir, env=ctx.environ)
    checks.extend(
        {
            "check_id": item.check_id,
            "level": item.level,
            "detail": item.detail,
            "metadata": item.metadata,
        }
        for item in orch_report.doctor_checks()
    )

    if not args.offline and bootstrap_cfg is not None:
        if bootstrap_cfg.access_mode == "http":
            # Never fall back to embedded mode on HTTP profile; transport failure raises BACKEND_UNAVAILABLE.
            with closing(
                open_http_client(
                    bootstrap_cfg,
                    ctx.environ,
                    as_token=ctx.options.actor_hint,
                    on_secret=ctx.redactor.register_secret,
                )
            ) as client:
                health = client.health_ready()
                identity = cast("WhoAmIView", client.ask(WhoAmI()))
                checks.append(
                    {
                        "check_id": "backend.http",
                        "level": "ok" if health.get("status") == "ready" else "warn",
                        "detail": (
                            f"endpoint={bootstrap_cfg.api_endpoint} status={health.get('status')} "
                            f"principal={identity.principal.principal_id}"
                        ),
                    }
                )
        elif (ctx.app is not None or bootstrap_cfg.access_mode == "embedded") and ctx._client is not None:  # pyright: ignore[reportPrivateUsage]
            result = cast("DoctorResult", ctx.client.ask(Doctor()))
            checks.extend(
                {
                    "check_id": check.id,
                    "level": "error" if check.status == "fail" else check.status,
                    "detail": check.message,
                }
                for check in result.checks
            )

    has_error = any(item["level"] == "error" for item in checks)
    has_warn = any(item["level"] == "warn" for item in checks)
    failed = has_error or (bool(args.strict) and has_warn)

    payload: dict[str, object] = {
        "ok": not failed,
        "strict": bool(args.strict),
        "orch_compat": {
            "matrix_case": orch_report.matrix_case,
            "effective_mode": orch_report.effective_mode,
            "external_version": orch_report.external_cli.version if orch_report.external_cli else None,
            "isolated_version": orch_report.isolated_cli.version if orch_report.isolated_cli else None,
            "active_cli_version": orch_report.active_cli_version,
            "active_wheel_version": orch_report.active_wheel_version,
            "external_untouched": orch_report.external_untouched,
            "network_used": orch_report.network_used,
        },
        "checks": checks,
    }

    def human(data: dict[str, object]) -> list[str]:
        rows = [
            [str(c["check_id"]), str(c["level"]), str(c["detail"])]
            for c in cast("list[dict[str, object]]", data["checks"])
        ]
        return render_table(ctx, ("check", "level", "detail"), rows)

    return render(
        ctx,
        payload,
        command=args.command_name,
        human=human,
        essential=lambda d: "ok" if d["ok"] else "failed",
        exit_code=1 if failed else 0,
    )


def register(sub: SubParsers) -> None:
    parser = sub.add_parser("doctor", help="run planner and orch compatibility diagnostics")
    parser.add_argument("--strict", action="store_true", help="treat warnings as failures")
    parser.add_argument("--offline", action="store_true", help="skip backend connectivity checks")
    parser.set_defaults(run=_doctor, command_name="platform.doctor")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup("doctor", "run planner and orch diagnostics", register, requires_backend=False, order=50),
)
