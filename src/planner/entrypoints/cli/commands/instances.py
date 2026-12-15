"""Instance profile management commands (``instance list|show|use|add|rebind``)."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from planner.entrypoints.cli._context import CliContext, CliSession, as_uuid
from planner.entrypoints.cli._http_client import open_http_client
from planner.entrypoints.cli._output import kv_lines, render, render_table
from planner.entrypoints.cli._profiles import activate_http_profile, verified_config
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.json_types import JsonObject
from planner.modules.access.public import WhoAmI, WhoAmIView
from planner.platform.config.bootstrap import BOOTSTRAP_SEARCH, BootstrapConfig
from planner.platform.config.sources.bootstrap import NewProfile, add_profile, cli_state_path, save_selection

from . import CommandGroup, SubParsers

__all__ = ["GROUPS", "register"]


def _endpoint_display(config: BootstrapConfig) -> str:
    if config.access_mode == "embedded":
        return "PostgreSQL"
    try:
        parsed = urlsplit(config.api_endpoint or "")
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            return f"{parsed.scheme}://{parsed.netloc}"
    except ValueError:
        pass
    raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Invalid API endpoint")


def _default_bootstrap_target(ctx: CliSession) -> Path:
    if ctx.options.bootstrap:
        return Path(ctx.options.bootstrap).expanduser().absolute()
    if env_path := ctx.environ.get("PLANNER_BOOTSTRAP"):
        return Path(env_path).expanduser().absolute()
    xdg = ctx.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser().absolute() if xdg else (ctx.home / ".config")
    return base / "planner" / "bootstrap.toml"


def _list(args: argparse.Namespace, ctx: CliSession) -> int:
    catalog = ctx.profile_catalog()
    selected = catalog.select(ctx.options.instance, Path.cwd())
    rows: list[JsonObject] = []
    for name in catalog.names:
        cfg = catalog.config(name)
        rows.append(
            {
                "name": name,
                "active": name == selected,
                "mode": cfg.access_mode,
                "endpoint": _endpoint_display(cfg),
                "instance_id": str(cfg.instance_id) if cfg.instance_id else None,
            }
        )

    def human(data: Mapping[str, object]) -> list[str]:
        table_rows = [
            [
                ("*" if r["active"] else "") + str(r["name"]),
                str(r["mode"]),
                str(r["endpoint"]),
                str(r["instance_id"] or "-"),
            ]
            for r in cast("list[dict[str, object]]", data["profiles"])
        ]
        return render_table(ctx, ("profile", "mode", "endpoint", "instance_id"), table_rows)

    return render(
        ctx,
        {"active": selected, "profiles": rows, "search": list(BOOTSTRAP_SEARCH)},
        command=args.command_name,
        human=human,
        essential=lambda d: str(d["active"]),
    )


def _show(args: argparse.Namespace, ctx: CliSession) -> int:
    catalog = ctx.profile_catalog()
    name = args.name or catalog.select(ctx.options.instance, Path.cwd())
    cfg = verified_config(catalog.config(name), name, ctx.environ, ctx.redactor.register_secret)
    health_payload: JsonObject = {"available": False}
    if cfg.access_mode == "http":
        with closing(
            open_http_client(
                cfg,
                ctx.environ,
                as_token=ctx.options.actor_hint,
                on_secret=ctx.redactor.register_secret,
            )
        ) as client:
            health = client.health_ready()
            identity = cast("WhoAmIView", client.ask(WhoAmI()))
            health_payload = {
                "available": True,
                "health": health.get("status"),
                "principal_id": str(identity.principal.principal_id),
            }
    payload = {
        "name": name,
        "mode": cfg.access_mode,
        "endpoint": _endpoint_display(cfg),
        "instance_id": str(cfg.instance_id) if cfg.instance_id else None,
        "state_dir": str(cfg.state_dir),
        "health": health_payload,
    }
    return render(
        ctx,
        payload,
        command=args.command_name,
        human=lambda p: kv_lines(
            ctx,
            [
                ("profile", p["name"]),
                ("mode", p["mode"]),
                ("endpoint", p["endpoint"]),
                ("instance_id", p["instance_id"] or "-"),
                ("available", cast("dict[str, object]", p["health"]).get("available")),
            ],
        ),
    )


def _use(args: argparse.Namespace, ctx: CliSession) -> int:
    catalog = ctx.profile_catalog()
    if args.name not in catalog.names:
        raise ValidationFailed(
            ErrorCode.INSTANCE_UNKNOWN,
            f"Unknown instance profile {args.name!r}",
            details={"name": args.name, "known": list(catalog.names)},
        )
    directory = None if args.global_scope else (Path(args.dir) if args.dir else Path.cwd())
    save_selection(cli_state_path(ctx.environ, ctx.home), name=args.name, directory=directory)
    payload = {
        "name": args.name,
        "scope": "global" if directory is None else str(directory.resolve()),
    }
    return render(
        ctx,
        payload,
        command=args.command_name,
        human=lambda p: f"selected instance {p['name']}",
        essential=lambda p: str(p["name"]),
    )


def _add_or_rebind(args: argparse.Namespace, ctx: CliSession) -> int:
    target = _default_bootstrap_target(ctx)
    previous: BootstrapConfig | None = None
    if args.verb == "rebind":
        cfg = ctx.profile_catalog().config(args.name)
        previous = verified_config(cfg, args.name, ctx.environ, ctx.redactor.register_secret)
        if previous.access_mode != "http":
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Rebind requires a verified HTTP profile")
    parsed_instance_id: UUID | None = None
    if args.instance_id is not None:
        parsed_instance_id = as_uuid(args.instance_id)
        if parsed_instance_id is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid instance UUID {args.instance_id!r}",
                details={"instance_id": args.instance_id},
            )
    if previous is not None:
        if parsed_instance_id is not None and parsed_instance_id != previous.instance_id:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                "Rebind cannot change the pinned instance_id",
                details={"expected": str(previous.instance_id), "actual": str(parsed_instance_id)},
            )
        expected: UUID | None = previous.instance_id
    else:
        expected = parsed_instance_id
        if args.mode == "http" and expected is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "--instance-id is required when adding an HTTP instance profile",
                details={"hint": "Pass --instance-id <server-instance-uuid>"},
            )
    ca_bundle = Path(args.ca_bundle).expanduser().absolute() if args.ca_bundle else None
    new = NewProfile(
        name=args.name,
        instance_id=expected or uuid4(),
        mode=args.mode,
        database_url=args.database_url,
        endpoint=args.api_endpoint,
        credential=args.credential,
        ca_bundle=ca_bundle,
    )
    if args.mode == "http":
        activate_http_profile(
            target,
            new,
            ctx.environ,
            ctx.home,
            on_secret=ctx.redactor.register_secret,
            expected=expected,
            previous=previous,
            allow_loopback_http=args.allow_loopback_http,
        )
    else:
        add_profile(target, new, home=ctx.home)
    action = "rebound" if previous is not None else "added"
    return render(
        ctx,
        {"name": args.name, "action": action, "instance_id": str(new.instance_id), "bootstrap": str(target)},
        command=args.command_name,
        human=lambda p: f"{p['action']} instance {p['name']}",
        essential=lambda p: str(p["name"]),
    )


def _run(args: argparse.Namespace, ctx: CliContext) -> int:
    if not isinstance(ctx, CliSession):
        raise TypeError("instance commands require CliSession")
    if args.verb == "list":
        return _list(args, ctx)
    if args.verb == "show":
        return _show(args, ctx)
    if args.verb == "use":
        return _use(args, ctx)
    return _add_or_rebind(args, ctx)


def register(sub: SubParsers) -> None:
    parser = sub.add_parser("instance", help="manage server and local instance profiles")
    verbs = parser.add_subparsers(dest="verb", required=True)

    p_list = verbs.add_parser("list", help="list configured instance profiles")
    p_list.set_defaults(run=_run, command_name="instance.list")

    p_show = verbs.add_parser("show", help="inspect an instance profile and verify server health")
    p_show.add_argument("name", nargs="?", default=None)
    p_show.set_defaults(run=_run, command_name="instance.show")

    p_use = verbs.add_parser("use", help="select an active instance profile")
    p_use.add_argument("name")
    p_use.add_argument("--dir", default=None)
    p_use.add_argument("--global", dest="global_scope", action="store_true")
    p_use.set_defaults(run=_run, command_name="instance.use")

    for verb in ("add", "rebind"):
        p_mod = verbs.add_parser(verb, help=f"{verb} an instance profile")
        p_mod.add_argument("name")
        p_mod.add_argument("--mode", choices=("http", "embedded"), default="http")
        p_mod.add_argument("--api-endpoint", default=None)
        p_mod.add_argument("--credential", default=None)
        p_mod.add_argument("--database-url", default=None)
        p_mod.add_argument("--instance-id", default=None)
        p_mod.add_argument("--ca-bundle", default=None)
        p_mod.add_argument("--allow-loopback-http", action="store_true")
        p_mod.set_defaults(run=_run, command_name=f"instance.{verb}")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup(
        "instance",
        "manage server and local instance profiles",
        register,
        requires_backend=False,
        order=15,
    ),
)
