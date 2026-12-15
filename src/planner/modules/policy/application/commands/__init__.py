"""Checks and mappings shared by the policy handlers, queries, and facade."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID

from planner.application_bus.context import CommandContext
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, NotFound, Unauthenticated, ValidationFailed
from planner.kernel.ids import PrincipalId, ProjectId, ScopeId, ToolIntentId, WorkspaceId
from planner.kernel.scopes import ScopeKind, ScopeRecord, ScopeRef, ScopeRegistry
from planner.modules.access.public import RbacAuthorizer
from planner.modules.policy.application.composition import compose_effective
from planner.modules.policy.domain.approval import Approval
from planner.modules.policy.domain.permission_set import PermissionLayer, PermissionSet
from planner.modules.policy.domain.profiles import parse_layer
from planner.modules.policy.domain.tool_intent import EffectKind, RiskClass, ToolIntent
from planner.modules.policy.generated import views
from planner.modules.policy.ports import ToolIntentRepository
from planner.modules.workspace.public import require_active_project, require_active_workspace

if TYPE_CHECKING:
    from planner.kernel.clock import Clock
    from planner.kernel.json_types import JsonValue
    from planner.kernel.ports_uow import UnitOfWork
    from planner.platform.config import EffectiveConfig

__all__ = [
    "SELF_PERMISSION",
    "Context",
    "admit",
    "allow_unconfined",
    "approval_single_use",
    "approver_still_authorized",
    "chain_of",
    "effective_for",
    "intent_scope",
    "intent_view",
    "layer_of",
    "require",
    "require_active_scope",
    "require_human",
    "require_operator",
    "risk_of",
    "setting",
    "workspace_of",
]

Context = CommandContext
SELF_PERMISSION: Final = "token.own"
_UNCONFINED_KEY: Final = "policy.host.allow_unconfined"
_CONFIG_NOT_VISIBLE: Final = frozenset({ErrorCode.CONFIG_SCOPE_NOT_ALLOWED, ErrorCode.CONFIG_UNKNOWN_KEY})
_APPROVE: Final = "intent.approve"


def admit(uow: UnitOfWork, ctx: CommandContext) -> None:
    """``UNAUTHENTICATED`` unless principal and credential are active."""
    RbacAuthorizer(ctx.clock).admit(uow, ctx.actor)


def chain_of(uow: UnitOfWork, scope_id: ScopeId) -> tuple[ScopeRecord, ...]:
    return uow.repo(ScopeRegistry).ancestors(ScopeId(scope_id))


def intent_scope(dto: object, uow: UnitOfWork) -> ScopeRef | None:
    """Bus ``scope_resolver`` for by-intent operations: the stored intent's scope, ``None`` if unknown."""
    intent_id = getattr(dto, "intent_id", None)
    if not isinstance(intent_id, UUID):
        return None
    try:
        scope_id = uow.repo(ToolIntentRepository).get(ToolIntentId(intent_id)).scope_id
        record = uow.repo(ScopeRegistry).get(scope_id)
    except NotFound:
        return None
    return ScopeRef(record.kind, record.id)


def workspace_of(chain: Sequence[ScopeRecord]) -> WorkspaceId:
    """The workspace of the scope; an intent lives inside one."""
    for record in reversed(chain):
        if record.workspace_id is not None:
            return record.workspace_id
    raise ValidationFailed(
        ErrorCode.SCHEMA_INVALID,
        "an intent belongs to a scope inside a workspace",
        details={"field": "scope_id", "reason": "scope_outside_workspace"},
    )


def require(uow: UnitOfWork, clock: Clock, actor: Actor, permission: str, scope_id: ScopeId) -> None:
    """``FORBIDDEN`` unless ``actor`` holds ``permission`` on ``scope_id`` now."""
    verdict = RbacAuthorizer(clock).authorize(uow, actor, permission, chain_of(uow, scope_id))
    if not verdict.allowed:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            f"{permission} is not granted here",
            details={
                "permission": permission,
                "scope_id": str(scope_id),
                "reason_code": verdict.reason_code or "",
            },
        )


def require_operator(uow: UnitOfWork, ctx: CommandContext, scope_id: ScopeId) -> None:
    """A human/service with ``run.control`` or a worker with ``worker.claim`` on ``scope_id``."""
    permission = "worker.claim" if ctx.actor.kind is PrincipalKind.WORKER else "run.control"
    require(uow, ctx.clock, ctx.actor, permission, scope_id)


def require_human(actor: Actor) -> None:
    """Approval and denial by a user require a human principal."""
    if actor.kind is not PrincipalKind.HUMAN:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "only a human approves or denies an intent",
            details={"permission": _APPROVE, "reason": "human_gate"},
        )


def require_active_scope(uow: UnitOfWork, scope_id: ScopeId) -> None:
    """``PROJECT_ARCHIVED`` when the project or workspace of the scope is not active."""
    chain = chain_of(uow, scope_id)
    projects = [record for record in chain if record.kind is ScopeKind.PROJECT]
    if projects:
        require_active_project(uow, ProjectId(projects[-1].id))
        return
    workspaces = [record for record in chain if record.kind is ScopeKind.WORKSPACE]
    if workspaces:
        require_active_workspace(uow, WorkspaceId(workspaces[-1].id))


def approver_still_authorized(
    uow: UnitOfWork, clock: Clock, approver_id: PrincipalId, scope_id: ScopeId
) -> bool:
    """The approver is a stored, active human who holds ``intent.approve`` on the scope now."""
    actor = Actor(principal_id=approver_id, kind=PrincipalKind.HUMAN, display_name="approver")
    try:
        verdict = RbacAuthorizer(clock).authorize(uow, actor, _APPROVE, chain_of(uow, scope_id))
    except Unauthenticated:
        return False
    return verdict.allowed


def setting(config: EffectiveConfig, key: str, default: JsonValue) -> JsonValue:
    value = config.get(key)
    return default if value is None else value


def approval_single_use(config: EffectiveConfig) -> bool:
    return setting(config, "policy.approval.single_use", True) is True


def allow_unconfined(config: EffectiveConfig) -> bool:
    """``policy.host.allow_unconfined`` is a host-chain key; not visible means not allowed (fail closed)."""
    try:
        return config.get(_UNCONFINED_KEY) is True
    except ValidationFailed as error:
        if error.code in _CONFIG_NOT_VISIBLE:
            return False
        raise


def layer_of(document: object, source: str) -> PermissionLayer | None:
    if document is None:
        return None
    to_json = getattr(document, "to_json", None)
    body = to_json() if callable(to_json) else document
    return parse_layer(cast("Mapping[str, object]", body), source=source)


def effective_for(
    config: EffectiveConfig,
    *,
    profile_id: str | None,
    role_layer: PermissionLayer | None,
    task_layer: PermissionLayer | None,
    interactive: bool = False,
) -> PermissionSet:
    return compose_effective(
        config,
        profile_id=profile_id,
        role_layer=role_layer,
        task_layer=task_layer,
        allow_unconfined=allow_unconfined(config),
        interactive=interactive,
    )


def risk_of(config: EffectiveConfig, kind: EffectKind) -> RiskClass:
    table = config.get("policy.effects.risk")
    if isinstance(table, Mapping):
        found = cast("Mapping[str, JsonValue]", table).get(EffectKind(kind).value)
        if isinstance(found, str):
            return RiskClass(found)
    return RiskClass.MEDIUM


def _approval_item(approval: Approval) -> views.IntentViewApprovalsItem:
    return views.IntentViewApprovalsItem(
        id=approval.id,
        intent_id=approval.intent_id,
        approver_id=approval.approver_id,
        decision=approval.decision.value,
        args_digest=approval.args_digest,
        single_use=approval.single_use,
        expires_at=approval.expires_at,
        used_at=approval.used_at,
        reason=approval.reason,
        created_at=approval.created_at,
    )


def intent_view(intent: ToolIntent, approvals: Sequence[Approval]) -> views.IntentView:
    return views.IntentView(
        intent_id=intent.id,
        kind=views.EffectKind(EffectKind(intent.kind).value),
        risk=views.RiskClass(RiskClass(intent.risk).value),
        state=intent.state.value,
        subject_ref=intent.subject_ref,
        created_at=intent.created_at,
        expires_at=intent.expires_at,
        scope_id=intent.scope_id,
        workspace_id=intent.workspace_id,
        actor_id=intent.actor_id,
        normalized_args=dict(intent.normalized_args),
        args_digest=intent.args_digest,
        reason=intent.reason,
        denied_reason=intent.denied_reason,
        row_version=intent.row_version,
        approvals=tuple(_approval_item(item) for item in approvals),
    )
