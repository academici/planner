"""Project and credential session binding shared by stdio MCP and HTTP Stage MCP."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID

from planner.application_bus.client import PlannerClient
from planner.kernel.actor import Actor, PrincipalKind, TokenGrant
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, NotFound, PreconditionFailed, Unauthenticated
from planner.kernel.ids import PrincipalId, ProjectId, RunId, ScopeId, TaskId, WorkspaceId
from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.access import public as access
from planner.modules.workspace import public as workspace

if TYPE_CHECKING:
    from planner.bootstrap.composition import App

__all__ = ["DEFAULT_MAX_RESPONSE_TOKENS", "McpSession"]

DEFAULT_MAX_RESPONSE_TOKENS: Final = 10_000


def _unauthenticated() -> Unauthenticated:
    return Unauthenticated(ErrorCode.UNAUTHENTICATED, "An active planner token is required")


def _actor_from_whoami(identity: access.WhoAmIView) -> Actor:
    token = identity.token
    if token is None or token.state != "active":
        raise _unauthenticated()
    principal = identity.principal
    return Actor(
        PrincipalId(principal.principal_id),
        PrincipalKind(principal.kind.value),
        principal.display_name,
        TokenGrant(
            token.token_id,
            token.kind.value,
            None if token.scope_id is None else ScopeId(token.scope_id),
            None if token.permissions is None else frozenset(token.permissions),
            token.assignment_id,
            token.step_id,
        ),
    )


def _project_from_token(client: PlannerClient, identity: access.WhoAmIView) -> workspace.ProjectView | None:
    token = identity.token
    if token is None or token.scope_id is None:
        return None
    candidates: list[UUID] = [token.scope_id]
    if token.kind.value == "assignment":
        candidates = [
            UUID(scope_id)
            for scope_id, permissions in identity.permissions_by_scope.items()
            if scope_id != str(token.scope_id) and "project.read" in permissions
        ]
    for candidate in candidates:
        try:
            return cast("workspace.ProjectView", client.ask(workspace.GetProject(project_id=candidate)))
        except NotFound:
            continue
    return None


@dataclass(frozen=True, slots=True)
class McpSession:
    """Bound credential and project context for MCP tool discovery and invocation."""

    actor: Actor
    project_id: ProjectId
    workspace_id: WorkspaceId
    client: PlannerClient
    limits: JsonObject = field(default_factory=dict[str, JsonValue])
    stage_tools: frozenset[str] | None = None
    run_id_override: RunId | None = None
    task_id_override: TaskId | None = None
    assignment_id_override: UUID | None = None
    step_id_override: UUID | None = None
    app: App | None = field(default=None, repr=False, compare=False)

    def allows_tool(self, name: str) -> bool:
        if self.stage_tools is None:
            return True
        if name == "planner_fetch" and bool(self.stage_tools):
            return True
        return (
            "*" in self.stage_tools
            or name in self.stage_tools
            or f"mcp:planner/{name}" in self.stage_tools
            or "mcp:planner/*" in self.stage_tools
        )

    @classmethod
    def open(
        cls,
        client: PlannerClient,
        *,
        project_id: UUID | None = None,
        stage_tools: frozenset[str] | None = None,
        run_id: RunId | None = None,
        task_id: TaskId | None = None,
        assignment_id: UUID | None = None,
        step_id: UUID | None = None,
        app: App | None = None,
    ) -> McpSession:
        identity = cast("access.WhoAmIView", client.ask(access.WhoAmI()))
        actor = _actor_from_whoami(identity)
        project = _project_from_token(client, identity) if project_id is None else None
        if project is None:
            if project_id is None:
                raise PreconditionFailed(
                    ErrorCode.NO_PROJECT_SCOPE,
                    "Select a project with --project or an assignment-scoped token",
                )
            project = cast("workspace.ProjectView", client.ask(workspace.GetProject(project_id=project_id)))
        return cls(
            actor=actor,
            project_id=ProjectId(project.project_id),
            workspace_id=WorkspaceId(project.workspace_id),
            client=client,
            stage_tools=stage_tools,
            run_id_override=run_id,
            task_id_override=task_id,
            assignment_id_override=assignment_id,
            step_id_override=step_id,
            app=app,
        )

    @property
    def max_response_tokens(self) -> int:
        raw = self.limits.get("api.mcp.max_response_tokens")
        return int(raw) if isinstance(raw, int) and raw > 0 else DEFAULT_MAX_RESPONSE_TOKENS

    @property
    def is_assignment(self) -> bool:
        return self.actor.grant is not None and self.actor.grant.kind == "assignment"

    @property
    def run_id(self) -> RunId | None:
        if self.run_id_override is not None:
            return self.run_id_override
        grant = self.actor.grant
        if grant is not None and grant.kind == "assignment" and grant.scope_id is not None:
            return RunId(grant.scope_id)
        return None

    @property
    def assignment_id(self) -> UUID | None:
        if self.assignment_id_override is not None:
            return self.assignment_id_override
        grant = self.actor.grant
        return None if grant is None else grant.assignment_id

    @property
    def task_id(self) -> TaskId | None:
        return self.task_id_override

    @property
    def is_stage_bound(self) -> bool:
        return self.assignment_id is not None or self.task_id_override is not None

    @property
    def step_id(self) -> UUID | None:
        if self.step_id_override is not None:
            return self.step_id_override
        grant = self.actor.grant
        return None if grant is None else grant.step_id

    def refresh(self) -> access.WhoAmIView:
        """Re-check the live credential and project read authority before every MCP operation."""
        target_scope: UUID = self.run_id if self.run_id is not None else self.project_id
        identity = cast("access.WhoAmIView", self.client.ask(access.WhoAmI(scope_id=target_scope)))
        live = _actor_from_whoami(identity)
        if live.principal_id != self.actor.principal_id or live.kind != self.actor.kind:
            raise _unauthenticated()
        if (
            self.actor.grant is not None
            and live.grant is not None
            and (
                live.grant.token_id != self.actor.grant.token_id
                or live.grant.kind != self.actor.grant.kind
                or live.grant.assignment_id != self.actor.grant.assignment_id
            )
        ):
            raise _unauthenticated()
        if "project.read" not in identity.effective_permissions:
            raise Forbidden(ErrorCode.FORBIDDEN, "project.read is not granted for the session project")
        return identity
