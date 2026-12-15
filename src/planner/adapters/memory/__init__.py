"""In-memory implementations of the repository ports, used by tests and the embedded memory backend.

``uow.py`` holds the transactional backend; ``core/`` and each ``<module>/`` subpackage expose a
``REPOSITORIES`` table that bootstrap merges. Policy in-memory repository adapters live here as
``POLICY_REPOSITORIES`` matching the PostgreSQL policy adapters' behavior.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Final, cast

from planner.adapters.memory.core.state import MemoryBackendState
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, InternalError, NotFound, ValidationFailed
from planner.kernel.ids import ScopeId, ToolIntentId, WorkspaceId
from planner.kernel.pagination import Cursor, Page, validate_cursor, validate_page_limit
from planner.modules.policy.domain.approval import Approval, ApprovalDecision, ApprovalId
from planner.modules.policy.domain.tool_intent import (
    ACTIVE_STATES,
    EffectKind,
    IntentState,
    ToolDecisionRecord,
    ToolIntent,
)
from planner.modules.policy.ports import (
    ApprovalRepository,
    DecisionAuditRepository,
    ToolIntentRepository,
)

__all__ = [
    "POLICY_REPOSITORIES",
    "POLICY_STATE_KEY",
    "MemoryApprovalRepository",
    "MemoryDecisionAuditRepository",
    "MemoryPolicyState",
    "MemoryToolIntentRepository",
    "policy_state",
]

POLICY_STATE_KEY: Final = "policy"
_POLICY_KEPT: Final = (
    "workspace_id",
    "scope_id",
    "subject_ref",
    "actor_id",
    "kind",
    "normalized_args",
    "args_digest",
    "risk",
    "reason",
    "created_at",
    "expires_at",
)


@dataclass
class MemoryPolicyState:
    intents: dict[ToolIntentId, ToolIntent] = field(default_factory=dict[ToolIntentId, ToolIntent])
    approvals: dict[ApprovalId, Approval] = field(default_factory=dict[ApprovalId, Approval])
    audit: list[ToolDecisionRecord] = field(default_factory=list[ToolDecisionRecord])


def policy_state(state: MemoryBackendState) -> MemoryPolicyState:
    found = state.modules.get(POLICY_STATE_KEY)
    if found is None:
        found = MemoryPolicyState()
        state.modules[POLICY_STATE_KEY] = found
    if not isinstance(found, MemoryPolicyState):
        raise InternalError(
            ErrorCode.INTERNAL_ERROR,
            "policy memory state is malformed",
            details={"module": POLICY_STATE_KEY},
        )
    return found


def _bad_cursor() -> ValidationFailed:
    return ValidationFailed(ErrorCode.SCHEMA_INVALID, "invalid page cursor", details={"field": "after"})


def _encode_cursor(moment: datetime, intent_id: ToolIntentId) -> Cursor:
    raw = json.dumps([moment.isoformat(), str(intent_id)], separators=(",", ":")).encode("utf-8")
    return validate_cursor(base64.urlsafe_b64encode(raw).decode("ascii"))


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        parts = json.loads(base64.urlsafe_b64decode(validate_cursor(cursor).encode("ascii")))
        items = cast("list[object]", parts) if isinstance(parts, list) else []
        if len(items) != 2 or not all(isinstance(item, str) for item in items):
            raise ValueError("cursor shape")
        return datetime.fromisoformat(cast("str", items[0])).isoformat(), cast("str", items[1])
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise _bad_cursor() from None


class _PolicyTables:
    def __init__(self, state: MemoryBackendState) -> None:
        self._state = state
        self._tables: MemoryPolicyState = policy_state(state)

    def _writable(self) -> MemoryPolicyState:
        self._state.core.require_writable()
        return self._tables


class MemoryToolIntentRepository(_PolicyTables):
    def get(self, intent_id: ToolIntentId) -> ToolIntent:
        found = self._tables.intents.get(intent_id)
        if found is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                "tool intent not found",
                details={"kind": "tool_intent", "ref": str(intent_id)},
            )
        return deepcopy(found)

    def get_for_update(self, intent_id: ToolIntentId) -> ToolIntent:
        return self.get(intent_id)

    def _open(self, scope_id: ScopeId, kind: EffectKind, digest: str) -> ToolIntent | None:
        return next(
            (
                item
                for item in self._tables.intents.values()
                if item.scope_id == scope_id
                and item.kind == kind
                and item.args_digest == digest
                and IntentState(item.state) in ACTIVE_STATES
            ),
            None,
        )

    def add(self, intent: ToolIntent) -> None:
        tables = self._writable()
        if intent.id in tables.intents or (
            IntentState(intent.state) in ACTIVE_STATES
            and self._open(intent.scope_id, intent.kind, intent.args_digest) is not None
        ):
            raise Conflict(
                ErrorCode.ALREADY_EXISTS, "tool intent already exists", details={"kind": "tool_intent"}
            )
        tables.intents[intent.id] = deepcopy(intent)

    def save(self, intent: ToolIntent, *, expected_version: int) -> None:
        tables = self._writable()
        current = self.get(intent.id)
        if current.row_version != expected_version:
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"version conflict: expected {expected_version}, actual {current.row_version}",
                details={"kind": "tool_intent", "expected": expected_version, "actual": current.row_version},
            )
        changed = [name for name in _POLICY_KEPT if getattr(current, name) != getattr(intent, name)]
        if changed:
            raise ValueError(f"a stored tool intent keeps its {', '.join(changed)}")
        tables.intents[intent.id] = deepcopy(intent)

    def find_active(self, scope_id: ScopeId, kind: EffectKind, args_digest: str) -> ToolIntent | None:
        found = self._open(scope_id, kind, args_digest)
        return None if found is None else deepcopy(found)

    def list(
        self,
        *,
        workspace_id: WorkspaceId,
        scope_id: ScopeId | None,
        state: IntentState | None,
        after: str | None,
        limit: int,
    ) -> Page[ToolIntent]:
        limit = validate_page_limit(limit)
        rows = sorted(
            (
                item
                for item in self._tables.intents.values()
                if item.workspace_id == workspace_id
                and (scope_id is None or item.scope_id == scope_id)
                and (state is None or item.state == state)
            ),
            key=lambda item: (item.created_at, str(item.id)),
        )
        if after is not None:
            start = _decode_cursor(after)
            rows = [item for item in rows if (item.created_at.isoformat(), str(item.id)) > start]
        items = [deepcopy(item) for item in rows[:limit]]
        following = _encode_cursor(items[-1].created_at, items[-1].id) if len(rows) > limit else None
        return Page(items=tuple(items), next=following)

    def expired(self, now: datetime, *, limit: int) -> tuple[ToolIntent, ...]:
        usable = {
            approval.intent_id
            for approval in self._tables.approvals.values()
            if approval.decision is ApprovalDecision.APPROVE and approval.expires_at > now
        }
        due = [
            item
            for item in self._tables.intents.values()
            if (item.state is IntentState.PROPOSED and item.expires_at <= now)
            or (item.state is IntentState.APPROVED and item.id not in usable)
        ]
        due.sort(key=lambda item: (item.expires_at, str(item.id)))
        return tuple(deepcopy(item) for item in due[:limit])


class MemoryApprovalRepository(_PolicyTables):
    def add(self, approval: Approval) -> None:
        tables = self._writable()
        if approval.id in tables.approvals:
            raise Conflict(ErrorCode.ALREADY_EXISTS, "approval already exists", details={"kind": "approval"})
        tables.approvals[approval.id] = approval

    def for_intent(self, intent_id: ToolIntentId) -> tuple[Approval, ...]:
        return tuple(
            sorted(
                (item for item in self._tables.approvals.values() if item.intent_id == intent_id),
                key=lambda item: (item.created_at, str(item.id)),
            )
        )

    def mark_used(self, approval_id: ApprovalId, used_at: datetime) -> None:
        tables = self._writable()
        found = tables.approvals.get(approval_id)
        if found is None or found.used_at is not None or found.decision is not ApprovalDecision.APPROVE:
            raise Forbidden(
                ErrorCode.APPROVAL_MISMATCH,
                "the approval has been used",
                details={"reason": "already_used", "approval_id": str(approval_id)},
            )
        tables.approvals[approval_id] = replace(found, used_at=used_at)


class MemoryDecisionAuditRepository(_PolicyTables):
    def add_many(self, records: Sequence[ToolDecisionRecord]) -> None:
        self._writable().audit.extend(records)

    def for_scope(
        self, scope_id: ScopeId, *, operation: str | None = None, limit: int = 200
    ) -> tuple[ToolDecisionRecord, ...]:
        rows = sorted(
            (
                item
                for item in self._tables.audit
                if item.scope_id == scope_id and (operation is None or item.operation == operation)
            ),
            key=lambda item: (item.at, str(item.id)),
        )
        return tuple(rows[:limit])


POLICY_REPOSITORIES: Mapping[type, Callable[[MemoryBackendState], object]] = MappingProxyType(
    {
        ToolIntentRepository: MemoryToolIntentRepository,
        ApprovalRepository: MemoryApprovalRepository,
        DecisionAuditRepository: MemoryDecisionAuditRepository,
    }
)
