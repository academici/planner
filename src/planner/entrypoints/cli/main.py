"""``planner`` CLI entrypoint: parse arguments, attach HTTP or embedded backend, dispatch."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, TextIO, cast, override

from planner import __version__
from planner.application_bus.client import PlannerClient
from planner.bootstrap.composition import App, build_app
from planner.kernel.actor import SYSTEM_PRINCIPAL_ID, Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, InternalError, PlannerError
from planner.kernel.ports_uow import Surface
from planner.platform.config.bootstrap import BootstrapConfig
from planner.platform.config.sources.bootstrap import ProfileCatalog

from ._context import CliContext, CliOptions, CliSession
from ._errors import EXIT_USAGE, run_guarded, sigterm_unwinds
from ._http_client import HttpTransport, open_http_client
from ._output import render_error
from ._profiles import verified_config
from .commands import GROUPS, SubParsers, register_all

__all__ = [
    "Backend",
    "BackendFactory",
    "app_backend",
    "build_parser",
    "console_main",
    "main",
    "production_backend",
]


@dataclass(frozen=True, slots=True)
class Backend:
    """Composed backend attached to a CLI session."""

    client: PlannerClient
    app: App | None = None
    bootstrap: BootstrapConfig | None = None
    close: Callable[[], None] | None = None


type BackendFactory = Callable[[CliOptions, Mapping[str, str]], Backend]


class _UsageArgumentParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        raise _ParserError(message)


class _ParserError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def build_parser() -> argparse.ArgumentParser:
    """Construct the ``planner`` CLI parser with global flags and planner-owned subcommands."""
    parser = _UsageArgumentParser(
        prog="planner",
        description="Provider-neutral project planning, revisions, and control-plane CLI",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON envelope")
    parser.add_argument("-q", "--quiet", action="store_true", help="print essential scalar output only")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="increase diagnostic verbosity")
    parser.add_argument("-y", "--yes", action="store_true", help="confirm actions without prompting")
    parser.add_argument("--no-color", action="store_true", help="disable ANSI color output")
    parser.add_argument("--as-token", default=None, help="explicit Bearer token")
    parser.add_argument("--scope", default=None, help="default target scope")
    parser.add_argument("--instance", default=None, help="select named instance profile")
    parser.add_argument("--bootstrap", default=None, help="path to bootstrap.toml")
    parser.add_argument("--set", dest="sets", action="append", default=[], help="override configuration key")
    parser.add_argument("--config", default=None, help="configuration document override")

    subparsers = cast("SubParsers", parser.add_subparsers(dest="group", required=True))
    register_all(subparsers)
    return parser


def _options_from(ns: argparse.Namespace) -> CliOptions:
    return CliOptions(
        json=bool(getattr(ns, "json", False)),
        quiet=bool(getattr(ns, "quiet", False)),
        verbosity=int(getattr(ns, "verbose", 0)),
        assume_yes=bool(getattr(ns, "yes", False)),
        no_color=bool(getattr(ns, "no_color", False)),
        actor_hint=cast("str | None", getattr(ns, "as_token", None)),
        scope=cast("str | None", getattr(ns, "scope", None)),
        instance=cast("str | None", getattr(ns, "instance", None)),
        bootstrap=cast("str | None", getattr(ns, "bootstrap", None)),
        sets=tuple(cast("list[str]", getattr(ns, "sets", []))),
        config=cast("str | None", getattr(ns, "config", None)),
    )


def app_backend(app: App, actor: Actor | None = None, *, surface: Surface = Surface.CLI) -> Backend:
    """Attach an already-composed ``App`` (embedded mode / tests)."""
    effective_actor = actor or Actor(
        principal_id=cast("Any", SYSTEM_PRINCIPAL_ID),
        kind=PrincipalKind.SERVICE,
        display_name="cli-system",
    )
    client = app.client(actor=effective_actor, surface=surface)
    return Backend(client=client, app=app, close=app.close)


def production_backend(
    options: CliOptions,
    environ: Mapping[str, str],
    on_secret: Callable[[str], None] = lambda _value: None,
    *,
    transport: HttpTransport | None = None,
) -> Backend:
    """Resolve the selected profile and open either ``HttpPlannerClient`` or embedded ``App``.

    An HTTP profile NEVER falls back to local embedded execution when the server is unreachable.
    """
    home = Path(environ["HOME"]) if "HOME" in environ else Path.home()
    catalog = ProfileCatalog.read(options.bootstrap, environ, home)
    selected = catalog.select(options.instance, Path.cwd())
    config = verified_config(catalog.config(selected), selected, environ, on_secret)

    if config.access_mode == "http":
        client = open_http_client(
            config,
            environ,
            as_token=options.actor_hint,
            on_secret=on_secret,
            transport=transport,
        )
        return Backend(client=client, app=None, bootstrap=config, close=client.close)

    # Embedded profile: memory backend only if no PostgreSQL DSN is configured.
    if config.database_url is None:
        app = build_app(backend="memory", web_auth=config.web_auth)
        return app_backend(app)
    raise CapabilityUnavailable(
        ErrorCode.CAPABILITY_UNAVAILABLE,
        "Embedded PostgreSQL CLI requires PostgreSQL backend wiring; use an HTTP profile or `planner db`",
        details={"mode": config.access_mode},
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    backend_factory: BackendFactory | None = None,
) -> int:
    """Parse arguments, execute the selected command, and return the process exit code."""
    eff_env = dict(os.environ if environ is None else environ)
    eff_home = home if home is not None else (Path(eff_env["HOME"]) if "HOME" in eff_env else Path.home())
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    parser = build_parser()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    except _ParserError as exc:
        err.write(f"usage error: {exc.message}\n")
        return EXIT_USAGE

    options = _options_from(args)
    session = CliSession(options=options, environ=eff_env, home=eff_home, stdout=out, stderr=err)

    def _default_factory(opts: CliOptions, env: Mapping[str, str]) -> Backend:
        return production_backend(opts, env, session.redactor.register_secret)

    factory: BackendFactory = backend_factory if backend_factory is not None else _default_factory

    attached: list[Backend] = []

    def _load_backend() -> tuple[PlannerClient, App | None, BootstrapConfig | None]:
        backend = factory(options, eff_env)
        attached.append(backend)
        return backend.client, backend.app, backend.bootstrap

    session._client_loader = _load_backend  # pyright: ignore[reportPrivateUsage]
    group_meta = next((g for g in GROUPS if g.name == getattr(args, "group", None)), None)
    command_name = str(getattr(args, "command_name", getattr(args, "group", "planner")))

    def _execute() -> int:
        if group_meta is not None and group_meta.requires_backend:
            _ = session.client
        runner = cast("Callable[[argparse.Namespace, CliContext], int]", args.run)
        return runner(args, session)

    def _on_planner_error(error: PlannerError) -> int:
        return render_error(session, error, command=command_name)

    def _on_unexpected(exc: Exception) -> int:
        return render_error(
            session,
            InternalError(
                ErrorCode.INTERNAL_ERROR,
                "Unexpected CLI failure",
                details={"type": type(exc).__name__},
            ),
            command=command_name,
        )

    try:
        with sigterm_unwinds():
            return run_guarded(_execute, on_planner_error=_on_planner_error, on_unexpected=_on_unexpected)
    finally:
        for backend in attached:
            if backend.close is not None:
                with closing(_Closer(backend.close)):
                    pass


class _Closer:
    def __init__(self, fn: Callable[[], None]) -> None:
        self._fn = fn

    def close(self) -> None:
        self._fn()


def console_main() -> NoReturn:
    """Console script entrypoint registered in ``pyproject.toml``."""
    sys.exit(main())
