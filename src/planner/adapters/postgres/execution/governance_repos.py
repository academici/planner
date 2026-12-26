"""PostgreSQL governance execution repositories (budgets, inbox, reviews, carry-forward, acceptance)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID

import psycopg

from planner.adapters.postgres.core.errors import translated_cursor
from planner.adapters.postgres.core.jsonb import require_aware
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, NotFound, PreconditionFailed
from planner.kernel.ids import (
    AttemptId,
    EntityId,
    PlanId,
    PrincipalId,
    ProjectId,
    RevisionId,
    RunId,
    TaskId,
    WorkspaceId,
)
from planner.modules.execution.domain.governance import (
    BudgetAccount,
    BudgetReservation,
    CarryForwardRecord,
    DecisionAnswer,
    DecisionRequest,
    DecisionRequestStatus,
    PlanAcceptanceRecord,
    ReviewRecord,
    ReviewRequestRecord,
    ReviewVerdict,
)
from planner.modules.execution.domain.models import CheckExecution

__all__ = [
    "PostgresBudgetRepository",
    "PostgresCarryForwardRepository",
    "PostgresCheckExecutionRepository",
    "PostgresInboxRepository",
    "PostgresPlanAcceptanceRepository",
    "PostgresReviewRepository",
]


class PostgresBudgetRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get_for_run(self, run_id: RunId) -> BudgetAccount | None:
        sql = """
        SELECT id, workspace_id, project_id, run_id, max_tokens, used_tokens, reserved_tokens,
               max_cost_microusd, used_cost_microusd, reserved_cost_microusd, row_version
          FROM planner_execution.budget_accounts
         WHERE run_id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return BudgetAccount(
                id=cast("UUID", row[0]),
                workspace_id=WorkspaceId(cast("UUID", row[1])),
                project_id=ProjectId(cast("UUID", row[2])),
                run_id=None if row[3] is None else RunId(cast("UUID", row[3])),
                max_tokens=int(row[4]),
                used_tokens=int(row[5]),
                reserved_tokens=int(row[6]),
                max_cost_microusd=int(row[7]),
                used_cost_microusd=int(row[8]),
                reserved_cost_microusd=int(row[9]),
                row_version=int(row[10]),
            )

    def add_account(self, account: BudgetAccount) -> None:
        sql = """
        INSERT INTO planner_execution.budget_accounts
            (id, workspace_id, project_id, run_id, max_tokens, used_tokens, reserved_tokens,
             max_cost_microusd, used_cost_microusd, reserved_cost_microusd, row_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    account.id,
                    account.workspace_id,
                    account.project_id,
                    account.run_id,
                    account.max_tokens,
                    account.used_tokens,
                    account.reserved_tokens,
                    account.max_cost_microusd,
                    account.used_cost_microusd,
                    account.reserved_cost_microusd,
                    account.row_version,
                ),
            )

    def save_account(self, account: BudgetAccount, *, expected_version: int) -> None:
        sql = """
        UPDATE planner_execution.budget_accounts
           SET used_tokens = %s, reserved_tokens = %s,
               used_cost_microusd = %s, reserved_cost_microusd = %s,
               row_version = %s
         WHERE id = %s AND row_version = %s
         RETURNING id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    account.used_tokens,
                    account.reserved_tokens,
                    account.used_cost_microusd,
                    account.reserved_cost_microusd,
                    account.row_version,
                    account.id,
                    expected_version,
                ),
            )
            if cur.fetchone() is None:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    f"budget account version conflict for {account.id}",
                    details={"kind": "budget_account", "expected": expected_version},
                )

    def add_reservation(self, reservation: BudgetReservation) -> None:
        sql = """
        INSERT INTO planner_execution.budget_reservations
            (id, account_id, run_id, task_id, tokens, cost_microusd, released, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    reservation.id,
                    reservation.account_id,
                    reservation.run_id,
                    reservation.task_id,
                    reservation.tokens,
                    reservation.cost_microusd,
                    reservation.released,
                    require_aware(reservation.created_at),
                ),
            )

    def _row_to_reservation(self, row: tuple[Any, ...]) -> BudgetReservation:
        return BudgetReservation(
            id=cast("UUID", row[0]),
            account_id=cast("UUID", row[1]),
            run_id=RunId(cast("UUID", row[2])),
            task_id=TaskId(cast("UUID", row[3])),
            tokens=int(row[4]),
            cost_microusd=int(row[5]),
            released=bool(row[6]),
            created_at=cast("datetime", row[7]),
        )

    def get_reservation(self, reservation_id: UUID) -> BudgetReservation:
        sql = """
        SELECT id, account_id, run_id, task_id, tokens, cost_microusd, released, created_at
          FROM planner_execution.budget_reservations
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (reservation_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND,
                    "budget reservation not found",
                    details={"reservation_id": str(reservation_id)},
                )
            return self._row_to_reservation(row)

    def list_open_reservations(self, account_id: UUID) -> tuple[BudgetReservation, ...]:
        sql = """
        SELECT id, account_id, run_id, task_id, tokens, cost_microusd, released, created_at
          FROM planner_execution.budget_reservations
         WHERE account_id = %s AND released = false
         ORDER BY created_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (account_id,))
            return tuple(self._row_to_reservation(row) for row in cur.fetchall())

    def release_reservation(
        self,
        reservation_id: UUID,
        *,
        account_id: UUID,
        run_id: RunId,
        expected_tokens: int | None = None,
        expected_cost_microusd: int | None = None,
    ) -> BudgetReservation:
        sql = """
        UPDATE planner_execution.budget_reservations
           SET released = true
         WHERE id = %s AND account_id = %s AND run_id = %s AND released = false
           AND (%s::bigint IS NULL OR tokens = %s)
           AND (%s::bigint IS NULL OR cost_microusd = %s)
         RETURNING id, account_id, run_id, task_id, tokens, cost_microusd, released, created_at
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    reservation_id,
                    account_id,
                    run_id,
                    expected_tokens,
                    expected_tokens,
                    expected_cost_microusd,
                    expected_cost_microusd,
                ),
            )
            row = cur.fetchone()
            if row is None:
                raise PreconditionFailed(
                    ErrorCode.INVALID_TRANSITION,
                    "budget reservation not found, does not belong to account/run, or is already released",
                    details={
                        "reservation_id": str(reservation_id),
                        "account_id": str(account_id),
                        "run_id": str(run_id),
                    },
                )
            return self._row_to_reservation(row)


class PostgresInboxRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def _row_to_request(self, row: tuple[Any, ...]) -> DecisionRequest:
        return DecisionRequest(
            id=cast("UUID", row[0]),
            workspace_id=WorkspaceId(cast("UUID", row[1])),
            project_id=ProjectId(cast("UUID", row[2])),
            run_id=RunId(cast("UUID", row[3])),
            task_id=TaskId(cast("UUID", row[4])),
            prompt=cast("str", row[5]),
            options=tuple(cast("Sequence[str]", row[6] or ())),
            status=DecisionRequestStatus(cast("str", row[7])),
            created_at=cast("datetime", row[8]),
            answered_at=cast("datetime | None", row[9]),
            row_version=int(row[10]),
            criterion_id=cast("str | None", row[11]),
        )

    def get_request(self, request_id: UUID) -> DecisionRequest:
        sql = """
        SELECT id, workspace_id, project_id, run_id, task_id, prompt, options, status,
               created_at, answered_at, row_version, criterion_id
          FROM planner_execution.decision_requests
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (request_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND, "decision request not found", details={"request_id": str(request_id)}
                )
            return self._row_to_request(row)

    def add_request(self, request: DecisionRequest) -> None:
        sql = """
        INSERT INTO planner_execution.decision_requests
            (id, workspace_id, project_id, run_id, task_id, prompt, options, status,
             created_at, answered_at, row_version, criterion_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    request.id,
                    request.workspace_id,
                    request.project_id,
                    request.run_id,
                    request.task_id,
                    request.prompt,
                    list(request.options),
                    request.status.value,
                    require_aware(request.created_at),
                    None if request.answered_at is None else require_aware(request.answered_at),
                    request.row_version,
                    request.criterion_id,
                ),
            )

    def save_request(self, request: DecisionRequest, *, expected_version: int) -> None:
        sql = """
        UPDATE planner_execution.decision_requests
           SET status = %s, answered_at = %s, row_version = %s
         WHERE id = %s AND row_version = %s
         RETURNING id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    request.status.value,
                    None if request.answered_at is None else require_aware(request.answered_at),
                    request.row_version,
                    request.id,
                    expected_version,
                ),
            )
            if cur.fetchone() is None:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    f"decision request version conflict for {request.id}",
                    details={"kind": "decision_request", "expected": expected_version},
                )

    def add_answer(self, answer: DecisionAnswer) -> None:
        sql = """
        INSERT INTO planner_execution.decision_answers
            (id, request_id, answered_by, chosen_option, rationale, answered_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    answer.id,
                    answer.request_id,
                    answer.answered_by,
                    answer.chosen_option,
                    answer.rationale,
                    require_aware(answer.answered_at),
                ),
            )

    def get_answer_for_request(self, request_id: UUID) -> DecisionAnswer | None:
        sql = """
        SELECT id, request_id, answered_by, chosen_option, rationale, answered_at
          FROM planner_execution.decision_answers
         WHERE request_id = %s
         ORDER BY answered_at DESC, id DESC
         LIMIT 1
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (request_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return DecisionAnswer(
                id=cast("UUID", row[0]),
                request_id=cast("UUID", row[1]),
                answered_by=PrincipalId(cast("UUID", row[2])),
                chosen_option=cast("str", row[3]),
                rationale=cast("str", row[4]),
                answered_at=cast("datetime", row[5]),
            )

    def list_open_for_run(self, run_id: RunId) -> tuple[DecisionRequest, ...]:
        sql = """
        SELECT id, workspace_id, project_id, run_id, task_id, prompt, options, status,
               created_at, answered_at, row_version, criterion_id
          FROM planner_execution.decision_requests
         WHERE run_id = %s AND status = 'open'
         ORDER BY created_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            return tuple(self._row_to_request(row) for row in cur.fetchall())

    def list_for_run(self, run_id: RunId, *, limit: int = 200) -> tuple[DecisionRequest, ...]:
        sql = """
        SELECT id, workspace_id, project_id, run_id, task_id, prompt, options, status,
               created_at, answered_at, row_version, criterion_id
          FROM planner_execution.decision_requests
         WHERE run_id = %s
         ORDER BY created_at DESC, id DESC
         LIMIT %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id, limit))
            return tuple(self._row_to_request(row) for row in cur.fetchall())

    def list_for_project(self, project_id: ProjectId, *, limit: int = 200) -> tuple[DecisionRequest, ...]:
        sql = """
        SELECT id, workspace_id, project_id, run_id, task_id, prompt, options, status,
               created_at, answered_at, row_version, criterion_id
          FROM planner_execution.decision_requests
         WHERE project_id = %s
         ORDER BY created_at DESC, id DESC
         LIMIT %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (project_id, limit))
            return tuple(self._row_to_request(row) for row in cur.fetchall())


class PostgresReviewRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def add_request(self, record: ReviewRequestRecord) -> None:
        sql = """
        INSERT INTO planner_execution.review_requests
            (id, workspace_id, project_id, run_id, plan_id, revision_id, repository,
             tree_digest, base_ref, head_ref, working_tree, profile, idempotency_key,
             request_digest, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    record.id,
                    record.workspace_id,
                    record.project_id,
                    record.run_id,
                    record.plan_id,
                    record.revision_id,
                    record.repository,
                    record.tree_digest,
                    record.base_ref,
                    record.head_ref,
                    record.working_tree,
                    record.profile,
                    record.idempotency_key,
                    record.request_digest,
                    require_aware(record.created_at),
                ),
            )

    def get_request_by_run(self, run_id: RunId) -> ReviewRequestRecord | None:
        sql = """
        SELECT id, workspace_id, project_id, run_id, plan_id, revision_id, repository,
               tree_digest, base_ref, head_ref, working_tree, profile, idempotency_key,
               request_digest, created_at
          FROM planner_execution.review_requests
         WHERE run_id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return ReviewRequestRecord(
                id=cast("UUID", row[0]),
                workspace_id=WorkspaceId(cast("UUID", row[1])),
                project_id=ProjectId(cast("UUID", row[2])),
                run_id=RunId(cast("UUID", row[3])),
                plan_id=None if row[4] is None else PlanId(cast("UUID", row[4])),
                revision_id=None if row[5] is None else RevisionId(cast("UUID", row[5])),
                repository=cast("str", row[6]),
                tree_digest=cast("str", row[7]),
                base_ref=cast("str | None", row[8]),
                head_ref=cast("str | None", row[9]),
                working_tree=bool(row[10]),
                profile=cast("str", row[11]),
                idempotency_key=cast("str | None", row[12]),
                request_digest=cast("str", row[13]),
                created_at=cast("datetime", row[14]),
            )

    def add_review(self, record: ReviewRecord) -> None:
        sql = """
        INSERT INTO planner_execution.reviews
            (id, run_id, task_id, profile, verdict, tree_digest, open_blockers, summary,
             recorded_at, attempt_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    record.id,
                    record.run_id,
                    record.task_id,
                    record.profile,
                    record.verdict.value,
                    record.tree_digest,
                    record.open_blockers,
                    record.summary,
                    require_aware(record.recorded_at),
                    record.attempt_id,
                ),
            )

    def _row_to_review(self, row: tuple[Any, ...]) -> ReviewRecord:
        return ReviewRecord(
            id=cast("UUID", row[0]),
            run_id=RunId(cast("UUID", row[1])),
            task_id=TaskId(cast("UUID", row[2])),
            profile=cast("str", row[3]),
            verdict=ReviewVerdict(cast("str", row[4])),
            tree_digest=cast("str", row[5]),
            open_blockers=int(row[6]),
            summary=cast("str", row[7]),
            recorded_at=cast("datetime", row[8]),
            attempt_id=None if row[9] is None else AttemptId(cast("UUID", row[9])),
        )

    def list_for_task(self, task_id: TaskId) -> tuple[ReviewRecord, ...]:
        sql = """
        SELECT id, run_id, task_id, profile, verdict, tree_digest, open_blockers, summary,
               recorded_at, attempt_id
          FROM planner_execution.reviews
         WHERE task_id = %s
         ORDER BY recorded_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (task_id,))
            return tuple(self._row_to_review(row) for row in cur.fetchall())

    def list_for_run(self, run_id: RunId) -> tuple[ReviewRecord, ...]:
        sql = """
        SELECT id, run_id, task_id, profile, verdict, tree_digest, open_blockers, summary,
               recorded_at, attempt_id
          FROM planner_execution.reviews
         WHERE run_id = %s
         ORDER BY recorded_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            return tuple(self._row_to_review(row) for row in cur.fetchall())


class PostgresCarryForwardRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def add(self, record: CarryForwardRecord) -> None:
        sql = """
        INSERT INTO planner_execution.result_carry_forwards
            (id, workspace_id, target_run_id, target_task_id, source_run_id, source_task_id,
             task_digest, output_digest, carried_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    record.id,
                    record.workspace_id,
                    record.target_run_id,
                    record.target_task_id,
                    record.source_run_id,
                    record.source_task_id,
                    record.task_digest,
                    record.output_digest,
                    require_aware(record.carried_at),
                ),
            )

    def list_for_run(self, target_run_id: RunId) -> tuple[CarryForwardRecord, ...]:
        sql = """
        SELECT id, workspace_id, target_run_id, target_task_id, source_run_id, source_task_id,
               task_digest, output_digest, carried_at
          FROM planner_execution.result_carry_forwards
         WHERE target_run_id = %s
         ORDER BY carried_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (target_run_id,))
            return tuple(
                CarryForwardRecord(
                    id=cast("UUID", row[0]),
                    workspace_id=WorkspaceId(cast("UUID", row[1])),
                    target_run_id=RunId(cast("UUID", row[2])),
                    target_task_id=TaskId(cast("UUID", row[3])),
                    source_run_id=RunId(cast("UUID", row[4])),
                    source_task_id=TaskId(cast("UUID", row[5])),
                    task_digest=cast("str", row[6]),
                    output_digest=cast("str", row[7]),
                    carried_at=cast("datetime", row[8]),
                )
                for row in cur.fetchall()
            )


class PostgresPlanAcceptanceRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def add(self, record: PlanAcceptanceRecord) -> None:
        sql = """
        INSERT INTO planner_execution.acceptance_decisions
            (id, workspace_id, run_id, plan_id, revision_id, accepted, reasons, decided_by, decided_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    record.id,
                    record.workspace_id,
                    record.run_id,
                    record.plan_id,
                    record.revision_id,
                    record.accepted,
                    list(record.reasons),
                    record.decided_by,
                    require_aware(record.decided_at),
                ),
            )

    def _row_to_record(self, row: tuple[Any, ...]) -> PlanAcceptanceRecord:
        return PlanAcceptanceRecord(
            id=cast("UUID", row[0]),
            workspace_id=WorkspaceId(cast("UUID", row[1])),
            run_id=RunId(cast("UUID", row[2])),
            plan_id=PlanId(cast("UUID", row[3])),
            revision_id=RevisionId(cast("UUID", row[4])),
            accepted=bool(row[5]),
            reasons=tuple(cast("Sequence[str]", row[6] or ())),
            decided_by=PrincipalId(cast("UUID", row[7])),
            decided_at=cast("datetime", row[8]),
        )

    def latest_for_run(self, run_id: RunId) -> PlanAcceptanceRecord | None:
        sql = """
        SELECT id, workspace_id, run_id, plan_id, revision_id, accepted, reasons, decided_by, decided_at
          FROM planner_execution.acceptance_decisions
         WHERE run_id = %s
         ORDER BY decided_at DESC, id DESC
         LIMIT 1
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            row = cur.fetchone()
            return None if row is None else self._row_to_record(row)

    def latest_for_plan(self, plan_id: PlanId) -> PlanAcceptanceRecord | None:
        sql = """
        SELECT id, workspace_id, run_id, plan_id, revision_id, accepted, reasons, decided_by, decided_at
          FROM planner_execution.acceptance_decisions
         WHERE plan_id = %s
         ORDER BY decided_at DESC, id DESC
         LIMIT 1
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (plan_id,))
            row = cur.fetchone()
            return None if row is None else self._row_to_record(row)


class PostgresCheckExecutionRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def _row_to_check(self, row: tuple[Any, ...]) -> CheckExecution:
        return CheckExecution(
            id=cast("UUID", row[0]),
            workspace_id=WorkspaceId(cast("UUID", row[1])),
            run_id=RunId(cast("UUID", row[2])),
            task_id=TaskId(cast("UUID", row[3])),
            revision_id=None if row[4] is None else RevisionId(cast("UUID", row[4])),
            check_spec_id=None if row[5] is None else EntityId(cast("UUID", row[5])),
            check_key=cast("str", row[6]),
            outcome=cast("str", row[7]),
            recorded_at=cast("datetime", row[8]),
        )

    def add(self, record: CheckExecution) -> None:
        sql = """
        INSERT INTO planner_execution.check_executions
            (id, workspace_id, run_id, task_id, revision_id, check_spec_id, check_key, outcome, recorded_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    record.id,
                    record.workspace_id,
                    record.run_id,
                    record.task_id,
                    record.revision_id,
                    record.check_spec_id,
                    record.check_key,
                    record.outcome,
                    require_aware(record.recorded_at),
                ),
            )

    def list_for_task(self, task_id: TaskId) -> tuple[CheckExecution, ...]:
        sql = """
        SELECT id, workspace_id, run_id, task_id, revision_id, check_spec_id, check_key, outcome, recorded_at
          FROM planner_execution.check_executions
         WHERE task_id = %s
         ORDER BY recorded_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (task_id,))
            return tuple(self._row_to_check(row) for row in cur.fetchall())

    def list_for_run(self, run_id: RunId) -> tuple[CheckExecution, ...]:
        sql = """
        SELECT id, workspace_id, run_id, task_id, revision_id, check_spec_id, check_key, outcome, recorded_at
          FROM planner_execution.check_executions
         WHERE run_id = %s
         ORDER BY recorded_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            return tuple(self._row_to_check(row) for row in cur.fetchall())
