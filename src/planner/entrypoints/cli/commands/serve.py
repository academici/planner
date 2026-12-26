"""HTTP API server command (``planner serve``)."""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path

from planner.bootstrap.composition import build_app
from planner.bootstrap.lifecycle import parse_bind
from planner.entrypoints.api.app import serve_asgi
from planner.entrypoints.api.auth import validate_web_auth_bind
from planner.entrypoints.cli._context import CliContext, CliSession
from planner.entrypoints.cli._output import render
from planner.entrypoints.cli._secrets import resolve_secret_ref
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, PreconditionFailed, ValidationFailed
from planner.platform.config.secrets import SecretRef

from . import CommandGroup, SubParsers

__all__ = ["GROUPS", "register"]


def _serve(args: argparse.Namespace, ctx: CliContext) -> int:
    if not isinstance(ctx, CliSession):
        raise TypeError("serve requires CliSession")
    if args.workers != 1:
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "planner serve supports exactly one worker")
    if args.background_only and args.no_background:
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID, "--background-only cannot be combined with --no-background"
        )
    if args.background_only:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "--background-only mode is not supported by planner serve yet",
        )
    bind = args.bind or "127.0.0.1:8765"
    parse_bind(bind)

    web_auth = None
    backend = args.backend
    settings_overrides: dict[str, object] = {}
    if not args.memory:
        try:
            catalog = ctx.profile_catalog()
            name = catalog.select(ctx.options.instance, Path.cwd())
            cfg = catalog.config(name)
            if cfg.access_mode == "http":
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID,
                    "planner serve cannot run against a remote HTTP client profile",
                )
            web_auth = cfg.web_auth
            settings_overrides["state_dir"] = str(cfg.state_dir)
            settings_overrides["blobs_root"] = str(cfg.blobs_root)
            if cfg.instance_id is not None:
                settings_overrides["instance_id"] = str(cfg.instance_id)
            if isinstance(cfg.database_url, SecretRef):
                settings_overrides["database_url"] = resolve_secret_ref(
                    cfg.database_url, ctx.environ, on_secret=ctx.redactor.register_secret
                ).reveal()
            elif isinstance(cfg.database_url, str) and cfg.database_url:
                ctx.redactor.register_secret(cfg.database_url)
                settings_overrides["database_url"] = cfg.database_url
            if isinstance(cfg.token_pepper, SecretRef):
                settings_overrides["auth.token_pepper"] = resolve_secret_ref(
                    cfg.token_pepper, ctx.environ, on_secret=ctx.redactor.register_secret
                ).reveal()
        except PreconditionFailed as exc:
            if exc.code is not ErrorCode.BOOTSTRAP_MISSING:
                raise
    else:
        backend = "memory"

    with closing(
        build_app(
            backend=backend,
            web_auth=web_auth,
            settings_overrides=settings_overrides or None,
        )
    ) as app:
        validate_web_auth_bind(bind, app.web_auth)
        serve_asgi(app, bind=bind, web_auth=app.web_auth, background_enabled=not args.no_background)
    return render(
        ctx,
        {"status": "stopped", "bind": bind, "background": not args.no_background},
        command=args.command_name,
        human=lambda _: "serve stopped",
    )


def register(sub: SubParsers) -> None:
    parser = sub.add_parser("serve", help="run the planner HTTP API server")
    parser.add_argument("--bind", default=None, metavar="HOST:PORT")
    parser.add_argument("--backend", default="memory", choices=("memory", "postgres"))
    parser.add_argument("--memory", action="store_true", help="serve with the in-memory control plane")
    parser.add_argument("--no-background", action="store_true")
    parser.add_argument("--background-only", action="store_true")
    parser.add_argument("--workers", type=int, default=1)
    parser.set_defaults(run=_serve, command_name="cli.serve")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup("serve", "run the planner HTTP API server", register, requires_backend=False, order=45),
)
