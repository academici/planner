"""``policy.propose_intent`` and the facade ``propose_intent``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import cast

from planner.application_bus.context import CommandContext
from planner.application_bus.registry import CommandSpec, IdempotencyMode
from planner.kernel.actor import SYSTEM_PRINCIPAL_ID, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict
from planner.kernel.ids import PrincipalId, ScopeId, ToolIntentId
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.policy.application.commands import (
    chain_of,
    effective_for,
    layer_of,
    require_active_scope,
    require_operator,
    risk_of,
    setting,
    workspace_of,
)
from planner.modules.policy.domain.approval import (
    Approval,
    ApprovalDecision,
    ApprovalId,
    auto_approval,
    is_system_approval,
    system_approval_holds,
    usable_approval,
)
from planner.modules.policy.domain.events import IntentApproved, IntentDenied, IntentProposed
from planner.modules.policy.domain.permission_set import PermissionSet
from planner.modules.policy.domain.tool_intent import (
    DeniedReason,
    EffectKind,
    EnforcementMode,
    IntentState,
    ToolIntent,
    deny,
    propose,
    transition_intent,
)
from planner.modules.policy.generated.commands import ProposeIntent
from planner.modules.policy.generated.results import ProposeIntentResult
from planner.modules.policy.ports import ApprovalRepository, ToolIntentRepository

__all__ = ["SPEC", "handle", "propose_in"]

_DEFAULT_PROPOSAL_TTL = 259200


def _has_human_approval(approvals: Sequence[Approval]) -> bool:
    return any(
        item.decision is ApprovalDecision.APPROVE and not is_system_approval(item) for item in approvals
    )


def _needs_human(kind: EffectKind, perms: PermissionSet) -> bool:
    return kind is EffectKind.FS_WRITE_EXTERNAL or kind in perms.effects_need_approval


def _approval_compatible(
    intent: ToolIntent, history: Sequence[Approval], perms: PermissionSet, now: datetime
) -> bool:
    usable = usable_approval(history, intent, now)
    if usable is None:
        return False
    return not is_system_approval(usable) or system_approval_holds(usable, intent, perms)


def _executing_conflict(intent_id: ToolIntentId) -> Conflict:
    return Conflict(
        ErrorCode.VERSION_CONFLICT,
        "an auto-approved intent is already executing while current policy requires human approval",
        details={"intent_id": str(intent_id), "reason": "incompatible_auto_approval"},
    )


def _revoke_auto_approved(uow: UnitOfWork, intents: ToolIntentRepository, locked: ToolIntent) -> None:
    revoked = deny(locked, DeniedReason.REVOKED)
    intents.save(revoked, expected_version=locked.row_version)
    uow.record(
        IntentDenied(
            intent_id=revoked.id,
            workspace_id=revoked.workspace_id,
            by=SYSTEM_PRINCIPAL_ID,
            reason=DeniedReason.REVOKED.value,
        )
    )


def _resolve_active(
    uow: UnitOfWork,
    intents: ToolIntentRepository,
    existing: ToolIntent,
    perms: PermissionSet,
    now: datetime,
) -> ToolIntent | None:
    """Reuse ``existing`` only when compatible with ``perms``; revoke incompatible auto-approvals."""
    if existing.state is IntentState.PROPOSED or not _needs_human(existing.kind, perms):
        return existing
    approvals_repo = uow.repo(ApprovalRepository)
    history = approvals_repo.for_intent(existing.id)
    if existing.state is IntentState.EXECUTING:
        if _has_human_approval(history):
            return existing
        raise _executing_conflict(existing.id)
    if existing.state is not IntentState.APPROVED:
        return None
    if _approval_compatible(existing, history, perms, now):
        return existing
    locked = intents.get_for_update(existing.id)
    if locked.state is IntentState.PROPOSED:
        return locked
    if locked.state is IntentState.EXECUTING:
        if _has_human_approval(approvals_repo.for_intent(locked.id)):
            return locked
        raise _executing_conflict(locked.id)
    if locked.state is IntentState.APPROVED:
        if _approval_compatible(locked, approvals_repo.for_intent(locked.id), perms, now):
            return locked
        _revoke_auto_approved(uow, intents, locked)
    return None


def propose_in(
    uow: UnitOfWork,
    ctx: CommandContext,
    *,
    scope_id: ScopeId,
    subject_ref: str,
    kind: EffectKind,
    args: Mapping[str, object],
    reason: str,
    perms: PermissionSet,
) -> ToolIntent:
    """Create or reuse an open intent in the caller's unit of work."""
    require_active_scope(uow, scope_id)
    workspace_id = workspace_of(chain_of(uow, scope_id))
    now = ctx.clock.now()
    ttl = timedelta(
        seconds=int(
            cast("int", setting(ctx.config, "policy.intents.proposal_ttl_seconds", _DEFAULT_PROPOSAL_TTL))
        )
    )
    candidate = propose(
        kind,
        args,
        perms,
        now,
        ttl,
        intent_id=ToolIntentId(ctx.ids.new_id()),
        workspace_id=workspace_id,
        scope_id=scope_id,
        subject_ref=subject_ref,
        actor_id=ctx.actor.principal_id,
        risk=risk_of(ctx.config, kind),
        reason=reason,
        mode=(
            EnforcementMode.AGENT_UNATTENDED
            if ctx.actor.kind is PrincipalKind.WORKER
            else EnforcementMode.INTERACTIVE
        ),
    )
    intents = uow.repo(ToolIntentRepository)
    if candidate.state is IntentState.PROPOSED:
        open_intent = intents.find_active(scope_id, candidate.kind, candidate.args_digest)
        if open_intent is not None:
            reused = _resolve_active(uow, intents, open_intent, perms, now)
            if reused is not None:
                return reused
    for _ in range(2):
        try:
            intents.add(candidate)
            break
        except Conflict as error:
            if error.code is not ErrorCode.ALREADY_EXISTS or candidate.state is not IntentState.PROPOSED:
                raise
            raced = intents.find_active(scope_id, candidate.kind, candidate.args_digest)
            if raced is None:
                raise
            reused = _resolve_active(uow, intents, raced, perms, now)
            if reused is not None:
                return reused
    else:
        raise Conflict(
            ErrorCode.VERSION_CONFLICT,
            "concurrent auto-approved intent conflicted with stricter approval requirements",
            details={"reason": "incompatible_auto_approval"},
        )
    uow.record(
        IntentProposed(
            intent_id=candidate.id,
            workspace_id=candidate.workspace_id,
            scope_id=candidate.scope_id,
            kind=candidate.kind,
            risk=candidate.risk,
            args_digest=candidate.args_digest,
            state=candidate.state,
            subject_ref=candidate.subject_ref,
        )
    )
    if candidate.state is IntentState.DENIED:
        uow.record(
            IntentDenied(
                intent_id=candidate.id,
                workspace_id=candidate.workspace_id,
                by=SYSTEM_PRINCIPAL_ID,
                reason=cast("str", candidate.denied_reason),
            )
        )
        return candidate
    approval = auto_approval(candidate, perms, now, approval_id=ApprovalId(ctx.ids.new_id()))
    if approval is None:
        return candidate
    uow.repo(ApprovalRepository).add(approval)
    approved = transition_intent(candidate, IntentState.APPROVED)
    intents.save(approved, expected_version=candidate.row_version)
    uow.record(
        IntentApproved(
            intent_id=approved.id,
            workspace_id=approved.workspace_id,
            approval_id=approval.id,
            approver_id=PrincipalId(approval.approver_id),
            auto=True,
            expires_at=approval.expires_at,
        )
    )
    return approved


def handle(cmd: ProposeIntent, ctx: CommandContext, uow: UnitOfWork) -> ProposeIntentResult:
    scope_id = ScopeId(cmd.scope_id)
    require_operator(uow, ctx, scope_id)
    perms = effective_for(
        ctx.config,
        profile_id=cmd.profile_id,
        role_layer=layer_of(cmd.role_layer, "role"),
        task_layer=layer_of(cmd.task_layer, "task"),
    )
    intent = propose_in(
        uow,
        ctx,
        scope_id=scope_id,
        subject_ref=cmd.subject_ref,
        kind=EffectKind(cmd.kind.value),
        args=cmd.args,
        reason=cmd.reason,
        perms=perms,
    )
    return ProposeIntentResult(
        intent_id=intent.id,
        state=intent.state.value,
        args_digest=intent.args_digest,
        needs_approval=intent.state is IntentState.PROPOSED,
    )


SPEC = CommandSpec(
    name="policy.propose_intent",
    dto=ProposeIntent,
    result=ProposeIntentResult,
    permission="policy.read",
    scope_of=lambda cmd: ScopeRef(ScopeKind.RUN, ScopeId(cmd.scope_id)),
    idempotency=IdempotencyMode.OPTIONAL,
    handler=handle,
)
