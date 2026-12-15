"""PostgreSQL ``ApprovalRepository`` (schema ``planner_policy``): append-only approvals."""

from __future__ import annotations

from datetime import datetime
from typing import Final, cast
from uuid import UUID

import psycopg

from planner.adapters.postgres.core.jsonb import require_aware
from planner.adapters.postgres.policy.mapping import Row, damaged, not_found, run
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden
from planner.kernel.ids import PrincipalId, ToolIntentId
from planner.modules.policy.domain.approval import Approval, ApprovalDecision, ApprovalId

__all__ = ["PostgresApprovalRepository"]

_COLUMNS: Final = (
    "SELECT id, intent_id, approver_id, decision, args_digest, single_use, expires_at, used_at, reason, "
    "created_at FROM planner_policy.approvals "
)
_FOR_INTENT: Final = _COLUMNS + "WHERE intent_id = %s ORDER BY created_at, id"
_INSERT: Final = """
INSERT INTO planner_policy.approvals
    (id, workspace_id, intent_id, approver_id, decision, args_digest, single_use, reason, created_at,
     expires_at, used_at)
SELECT %s, workspace_id, id, %s, %s, %s, %s, %s, %s, %s, %s FROM planner_policy.tool_intents WHERE id = %s
ON CONFLICT DO NOTHING RETURNING id
"""
_INTENT_EXISTS: Final = "SELECT 1 FROM planner_policy.tool_intents WHERE id = %s"
_MARK_USED: Final = """
UPDATE planner_policy.approvals SET used_at = %s
 WHERE id = %s AND used_at IS NULL AND decision = 'approve'
RETURNING id
"""


def _approval(row: Row) -> Approval:
    try:
        return Approval(
            id=ApprovalId(cast("UUID", row[0])),
            intent_id=ToolIntentId(cast("UUID", row[1])),
            approver_id=PrincipalId(cast("UUID", row[2])),
            decision=ApprovalDecision(cast("str", row[3])),
            args_digest=cast("str", row[4]),
            single_use=cast("bool", row[5]),
            expires_at=cast("datetime", row[6]),
            used_at=cast("datetime | None", row[7]),
            reason=cast("str", row[8]),
            created_at=cast("datetime", row[9]),
        )
    except (TypeError, ValueError) as exc:
        raise damaged("approvals", row[0], exc) from exc


class PostgresApprovalRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def add(self, approval: Approval) -> None:
        params = (
            approval.id,
            approval.approver_id,
            ApprovalDecision(approval.decision).value,
            approval.args_digest,
            approval.single_use,
            approval.reason,
            require_aware(approval.created_at),
            require_aware(approval.expires_at),
            None if approval.used_at is None else require_aware(approval.used_at),
            approval.intent_id,
        )
        if run(lambda: self._conn.execute(_INSERT, params).fetchone()) is not None:
            return
        if run(lambda: self._conn.execute(_INTENT_EXISTS, (approval.intent_id,)).fetchone()) is None:
            raise not_found("tool_intent", approval.intent_id)
        raise Conflict(ErrorCode.ALREADY_EXISTS, "approval already exists", details={"kind": "approval"})

    def for_intent(self, intent_id: ToolIntentId) -> tuple[Approval, ...]:
        rows = run(lambda: self._conn.execute(_FOR_INTENT, (intent_id,)).fetchall())
        return tuple(_approval(row) for row in rows)

    def mark_used(self, approval_id: ApprovalId, used_at: datetime) -> None:
        if (
            run(lambda: self._conn.execute(_MARK_USED, (require_aware(used_at), approval_id)).fetchone())
            is None
        ):
            raise Forbidden(
                ErrorCode.APPROVAL_MISMATCH,
                "the approval has been used",
                details={"reason": "already_used", "approval_id": str(approval_id)},
            )
