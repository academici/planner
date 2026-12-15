"""CLI context protocol and session implementation."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TextIO, cast
from uuid import UUID

from planner.application_bus.client import PlannerClient, new_request_id
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, NotFound, ValidationFailed
from planner.kernel.ids import HostId, PlanId, ProjectId, RevisionId, RunId, WorkspaceId
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.planning.public import DraftId
from planner.modules.workspace.public import ListProjects, ListWorkspaces
from planner.platform.config.bootstrap import BootstrapConfig
from planner.platform.config.sources.bootstrap import (
    ProfileCatalog,
    cli_state_path,
    edit_cli_state,
    read_cli_state,
)
from planner.platform.logging.redaction import Redactor
from planner.platform.system_clock import SystemClock
from planner.platform.system_ids import Uuid7Generator

if TYPE_CHECKING:
    from planner.bootstrap.composition import App

__all__ = [
    "CliContext",
    "CliOptions",
    "CliSession",
    "as_uuid",
]


def as_uuid(text: str | None) -> UUID | None:
    if not text:
        return None
    try:
        return UUID(text.strip())
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class CliOptions:
    """Global CLI flags parsed before subcommand dispatch."""

    json: bool = False
    quiet: bool = False
    verbosity: int = 0
    assume_yes: bool = False
    no_color: bool = False
    actor_hint: str | None = None
    scope: str | None = None
    instance: str | None = None
    bootstrap: str | None = None
    sets: tuple[str, ...] = ()
    config: str | None = None


class CliContext(Protocol):
    """Contract passed to every CLI subcommand handler."""

    @property
    def client(self) -> PlannerClient: ...
    @property
    def app(self) -> App | None: ...
    @property
    def bootstrap_config(self) -> BootstrapConfig | None: ...
    @property
    def options(self) -> CliOptions: ...
    @property
    def environ(self) -> Mapping[str, str]: ...
    @property
    def home(self) -> Path: ...
    @property
    def json(self) -> bool: ...
    @property
    def quiet(self) -> bool: ...
    @property
    def verbose(self) -> bool: ...
    @property
    def assume_yes(self) -> bool: ...
    @property
    def request_id(self) -> str: ...
    @property
    def stdout(self) -> TextIO: ...
    @property
    def stderr(self) -> TextIO: ...
    @property
    def redactor(self) -> Redactor: ...

    def profile_catalog(self) -> ProfileCatalog: ...
    def new_idempotency_key(self) -> str: ...
    def resolve_workspace(self, text: str | None) -> WorkspaceId: ...
    def resolve_project(self, text: str | None) -> ProjectId: ...
    def resolve_plan(self, text: str, *, project: ProjectId | None = None) -> PlanId: ...
    def resolve_revision(self, plan_id: PlanId, text: str | None) -> RevisionId: ...
    def resolve_draft(self, plan_id: PlanId, text: str | None) -> DraftId: ...
    def resolve_run(self, text: str) -> RunId: ...
    def resolve_scope(self, text: str | None) -> ScopeRef: ...
    def resolve_host(self, text: str | None) -> HostId: ...
    def save_context(self, *, workspace_id: str | None = None, project_id: str | None = None) -> None: ...


@dataclass(slots=True)
class CliSession:
    """Live per-invocation CLI session."""

    options: CliOptions
    environ: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    home: Path = field(default_factory=Path.home)
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    stderr: TextIO = field(default_factory=lambda: sys.stderr)
    redactor: Redactor = field(default_factory=Redactor)
    _client: PlannerClient | None = None
    _app: App | None = None
    _bootstrap: BootstrapConfig | None = None
    _client_loader: Callable[[], tuple[PlannerClient, App | None, BootstrapConfig | None]] | None = None
    _ids: Uuid7Generator = field(default_factory=lambda: Uuid7Generator(SystemClock()))
    request_id: str = field(default="")

    def __post_init__(self) -> None:
        if not self.request_id:
            self.request_id = new_request_id(self._ids)
        if self.options.actor_hint:
            self.redactor.register_secret(self.options.actor_hint)

    def _ensure_backend(self) -> None:
        if self._client is not None:
            return
        if self._client_loader is None:
            raise CapabilityUnavailable(
                ErrorCode.CAPABILITY_UNAVAILABLE, "No planner backend is attached to this command"
            )
        client, app, bootstrap = self._client_loader()
        self._client = client
        self._app = app
        self._bootstrap = bootstrap

    @property
    def client(self) -> PlannerClient:
        self._ensure_backend()
        assert self._client is not None  # noqa: S101 -- ensured above
        return self._client

    @property
    def app(self) -> App | None:
        self._ensure_backend()
        return self._app

    @property
    def bootstrap_config(self) -> BootstrapConfig | None:
        return self._bootstrap

    @property
    def json(self) -> bool:
        return self.options.json

    @property
    def quiet(self) -> bool:
        return self.options.quiet

    @property
    def verbose(self) -> bool:
        return self.options.verbosity > 0

    @property
    def assume_yes(self) -> bool:
        return self.options.assume_yes

    def profile_catalog(self) -> ProfileCatalog:
        return ProfileCatalog.read(self.options.bootstrap, self.environ, self.home)

    def new_idempotency_key(self) -> str:
        if self._client is not None:
            return self._client.new_idempotency_key()
        return "idem_" + self._ids.new_id().hex

    def _state_file(self) -> Path:
        return cli_state_path(self.environ, self.home)

    def save_context(self, *, workspace_id: str | None = None, project_id: str | None = None) -> None:
        state_file = self._state_file()
        with edit_cli_state(state_file) as state:
            if workspace_id is not None:
                state["workspace_id"] = workspace_id
            if project_id is not None:
                state["project_id"] = project_id

    def _find_workspace_by_slug(self, slug: str) -> WorkspaceId:
        after: str | None = None
        while True:
            listing = cast("Any", self.client.ask(ListWorkspaces(after=after, limit=100)))
            for item in getattr(listing, "items", ()):
                if getattr(item, "slug", None) == slug:
                    return WorkspaceId(item.workspace_id)
            after = cast("str | None", getattr(listing, "next", None))
            if not after:
                break
        raise NotFound(ErrorCode.NOT_FOUND, f"Workspace {slug!r} not found")

    def _find_project_by_slug(self, workspace_id: WorkspaceId, slug: str) -> ProjectId:
        after: str | None = None
        while True:
            listing = cast(
                "Any", self.client.ask(ListProjects(workspace_id=workspace_id, after=after, limit=100))
            )
            for item in getattr(listing, "items", ()):
                if getattr(item, "slug", None) == slug:
                    return ProjectId(item.project_id)
            after = cast("str | None", getattr(listing, "next", None))
            if not after:
                break
        raise NotFound(ErrorCode.NOT_FOUND, f"Project {slug!r} not found")

    def resolve_workspace(self, text: str | None) -> WorkspaceId:
        candidate = text or self.environ.get("PLANNER_WORKSPACE")
        if candidate is None:
            state = read_cli_state(self._state_file())
            raw_ws = state.get("workspace_id")
            if isinstance(raw_ws, str):
                candidate = raw_ws
        if candidate is not None:
            if (parsed := as_uuid(candidate)) is not None:
                return WorkspaceId(parsed)
            return self._find_workspace_by_slug(candidate)
        listing = cast("Any", self.client.ask(ListWorkspaces(limit=2)))
        items = getattr(listing, "items", ())
        if len(items) == 1:
            return WorkspaceId(items[0].workspace_id)
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Workspace reference is required",
            details={"hint": "Pass --workspace <id-or-slug>"},
        )

    def resolve_project(self, text: str | None) -> ProjectId:
        candidate = text or self.environ.get("PLANNER_PROJECT")
        if candidate is None:
            state = read_cli_state(self._state_file())
            raw_proj = state.get("project_id")
            if isinstance(raw_proj, str):
                candidate = raw_proj
        if candidate is not None:
            if (parsed := as_uuid(candidate)) is not None:
                return ProjectId(parsed)
            if "/" in candidate:
                ws_slug, _, proj_slug = candidate.partition("/")
                if not ws_slug or not proj_slug:
                    raise ValidationFailed(
                        ErrorCode.SCHEMA_INVALID, f"Invalid project reference {candidate!r}"
                    )
                ws_id = self.resolve_workspace(ws_slug)
                return self._find_project_by_slug(ws_id, proj_slug)
            ws_id = self.resolve_workspace(None)
            return self._find_project_by_slug(ws_id, candidate)
        ws_id = self.resolve_workspace(None)
        listing = cast("Any", self.client.ask(ListProjects(workspace_id=ws_id, limit=2)))
        items = getattr(listing, "items", ())
        if len(items) == 1:
            return ProjectId(items[0].project_id)
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Project reference is required",
            details={"hint": "Pass --project <id-or-slug>"},
        )

    def resolve_plan(self, text: str, *, project: ProjectId | None = None) -> PlanId:
        del project
        if (parsed := as_uuid(text)) is not None:
            return PlanId(parsed)
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid plan UUID {text!r}")

    def resolve_revision(self, plan_id: PlanId, text: str | None) -> RevisionId:
        del plan_id
        if text is not None and (parsed := as_uuid(text)) is not None:
            return RevisionId(parsed)
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Revision UUID is required")

    def resolve_draft(self, plan_id: PlanId, text: str | None) -> DraftId:
        del plan_id
        if text is not None and (parsed := as_uuid(text)) is not None:
            return DraftId(parsed)
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Draft UUID is required")

    def resolve_run(self, text: str) -> RunId:
        if (parsed := as_uuid(text)) is not None:
            return RunId(parsed)
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid run UUID {text!r}")

    def resolve_host(self, text: str | None) -> HostId:
        if text is not None and (parsed := as_uuid(text)) is not None:
            return HostId(parsed)
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Host UUID is required")

    def resolve_scope(self, text: str | None) -> ScopeRef:
        raw = (text or self.options.scope or "instance").strip()
        if raw == "instance":
            instance_id = (
                self._bootstrap.instance_id
                if self._bootstrap is not None and self._bootstrap.instance_id is not None
                else UUID(int=0)
            )
            return ScopeRef(ScopeKind.INSTANCE, cast("Any", instance_id))
        kind_raw, sep, id_raw = raw.partition(":")
        if not sep:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid scope {raw!r}")
        try:
            kind = ScopeKind(kind_raw)
            uid = UUID(id_raw)
        except ValueError as exc:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid scope {raw!r}") from exc
        return ScopeRef(kind, cast("Any", uid))
