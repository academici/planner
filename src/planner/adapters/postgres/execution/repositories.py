"""PostgreSQL core execution repositories (runs, bundles, tasks, attempts, assignments, decisions)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

import psycopg

from planner.adapters.postgres.core.errors import translated_cursor
from planner.adapters.postgres.core.jsonb import require_aware, to_jsonb
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, NotFound
from planner.kernel.ids import (
    AttemptId,
    EntityId,
    HostId,
    PlanId,
    PrincipalId,
    ProjectId,
    ResourceVersionId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.modules.execution.domain.models import (
    Assignment,
    AssignmentLease,
    AssignmentState,
    Attempt,
    AttemptStage,
    AttemptState,
    DecisionRecord,
    EdgeKind,
    ExecutionBundle,
    ResourcePin,
    Run,
    RunKind,
    RunStatus,
    RunTask,
    RunTaskEdge,
    StageState,
    TaskKind,
    TaskStatus,
    thaw_json,
)

__all__ = [
    "PostgresAssignmentRepository",
    "PostgresAttemptRepository",
    "PostgresDecisionRecordRepository",
    "PostgresExecutionBundleRepository",
    "PostgresRunRepository",
    "PostgresRunTaskRepository",
]

_RUN_COLS: Final = """
SELECT id, workspace_id, project_id, scope_id, kind, status, plan_id, revision_id,
       spec_id, spec_digest, created_by, created_at, updated_at, emergency_stopped,
       max_units, deadline_at, idempotency_key, request_digest, row_version
  FROM planner_execution.runs
"""

_TASK_COLS: Final = """
SELECT id, run_id, workspace_id, plan_id, revision_id, spec_entity_id, spec_entity_kind,
       display_key, position, kind, status, work_kind, profile, review_mode, review_profile,
       declared_write_scope, checks, task_digest, required_host_id, current_attempt_id,
       attempt_count, check_fix_rounds, review_rounds, fencing_epoch,
       carried_forward_from_task_id, output_digest, last_activity_at, row_version
  FROM planner_execution.run_tasks
"""


def _row_to_run(row: tuple[Any, ...]) -> Run:
    return Run(
        id=RunId(cast("UUID", row[0])),
        workspace_id=WorkspaceId(cast("UUID", row[1])),
        project_id=ProjectId(cast("UUID", row[2])),
        scope_id=ScopeId(cast("UUID", row[3])),
        kind=RunKind(cast("str", row[4])),
        status=RunStatus(cast("str", row[5])),
        plan_id=None if row[6] is None else PlanId(cast("UUID", row[6])),
        revision_id=None if row[7] is None else RevisionId(cast("UUID", row[7])),
        spec_id=cast("str", row[8]),
        spec_digest=cast("str", row[9]),
        created_by=PrincipalId(cast("UUID", row[10])),
        created_at=cast("datetime", row[11]),
        updated_at=cast("datetime", row[12]),
        emergency_stopped=bool(row[13]),
        max_units=int(row[14]),
        deadline_at=cast("datetime | None", row[15]),
        idempotency_key=cast("str | None", row[16]),
        request_digest=cast("str | None", row[17]),
        row_version=int(row[18]),
    )


def _row_to_task(row: tuple[Any, ...]) -> RunTask:
    raw_scope = row[15]
    scope = (
        None
        if raw_scope is None
        else tuple(dict(item) for item in cast("Sequence[Mapping[str, str]]", raw_scope))
    )
    return RunTask(
        id=TaskId(cast("UUID", row[0])),
        run_id=RunId(cast("UUID", row[1])),
        workspace_id=WorkspaceId(cast("UUID", row[2])),
        plan_id=None if row[3] is None else PlanId(cast("UUID", row[3])),
        revision_id=None if row[4] is None else RevisionId(cast("UUID", row[4])),
        spec_entity_id=None if row[5] is None else EntityId(cast("UUID", row[5])),
        spec_entity_kind=cast("str | None", row[6]),
        display_key=cast("str", row[7]),
        position=int(row[8]),
        kind=TaskKind(cast("str", row[9])),
        status=TaskStatus(cast("str", row[10])),
        work_kind=cast("str", row[11]),
        profile=cast("str", row[12]),
        review_mode=cast("str", row[13]),
        review_profile=cast("str | None", row[14]),
        declared_write_scope=scope,
        checks=tuple(cast("Sequence[str]", row[16] or ())),
        task_digest=cast("str", row[17]),
        required_host_id=None if row[18] is None else HostId(cast("UUID", row[18])),
        current_attempt_id=None if row[19] is None else AttemptId(cast("UUID", row[19])),
        attempt_count=int(row[20]),
        check_fix_rounds=int(row[21]),
        review_rounds=int(row[22]),
        fencing_epoch=int(row[23]),
        carried_forward_from_task_id=None if row[24] is None else TaskId(cast("UUID", row[24])),
        output_digest=cast("str | None", row[25]),
        last_activity_at=cast("datetime | None", row[26]),
        row_version=int(row[27]),
    )


class PostgresRunRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, run_id: RunId) -> Run:
        with translated_cursor(self._conn) as cur:
            cur.execute(_RUN_COLS + " WHERE id = %s", (run_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND, "run not found", details={"kind": "run", "ref": str(run_id)}
                )
            return _row_to_run(row)

    def add(self, run: Run) -> None:
        sql = """
        INSERT INTO planner_execution.runs
            (id, workspace_id, project_id, scope_id, kind, status, plan_id, revision_id,
             spec_id, spec_digest, created_by, created_at, updated_at, emergency_stopped,
             max_units, deadline_at, idempotency_key, request_digest, row_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    run.id,
                    run.workspace_id,
                    run.project_id,
                    run.scope_id,
                    run.kind.value,
                    run.status.value,
                    run.plan_id,
                    run.revision_id,
                    run.spec_id,
                    run.spec_digest,
                    run.created_by,
                    require_aware(run.created_at),
                    require_aware(run.updated_at),
                    run.emergency_stopped,
                    run.max_units,
                    None if run.deadline_at is None else require_aware(run.deadline_at),
                    run.idempotency_key,
                    run.request_digest,
                    run.row_version,
                ),
            )

    def save(self, run: Run, *, expected_version: int) -> None:
        sql = """
        UPDATE planner_execution.runs
           SET status = %s, emergency_stopped = %s, updated_at = %s, row_version = %s
         WHERE id = %s AND row_version = %s
         RETURNING id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    run.status.value,
                    run.emergency_stopped,
                    require_aware(run.updated_at),
                    run.row_version,
                    run.id,
                    expected_version,
                ),
            )
            if cur.fetchone() is None:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    f"run version conflict for {run.id}",
                    details={"kind": "run", "expected": expected_version},
                )

    def lock_dispatch(self, project_id: ProjectId) -> None:
        """Serialize short claim transactions across workers for one project."""
        with translated_cursor(self._conn) as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"planner-dispatch:{project_id}",)
            )

    def list_active_for_project(self, project_id: ProjectId) -> tuple[Run, ...]:
        sql = (
            _RUN_COLS
            + " WHERE project_id = %s AND status IN ('created', 'ready', 'running', 'paused', 'waiting') "
            "ORDER BY created_at, id"
        )
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (project_id,))
            return tuple(_row_to_run(row) for row in cur.fetchall())

    def list_for_project(self, project_id: ProjectId, *, limit: int = 100) -> tuple[Run, ...]:
        sql = _RUN_COLS + " WHERE project_id = %s ORDER BY created_at DESC, id DESC LIMIT %s"
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (project_id, limit))
            return tuple(_row_to_run(row) for row in cur.fetchall())

    def list_active(self, *, limit: int = 100) -> tuple[Run, ...]:
        sql = (
            _RUN_COLS + " WHERE status IN ('created', 'ready', 'running', 'paused', 'waiting') "
            "ORDER BY created_at, id LIMIT %s"
        )
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (limit,))
            return tuple(_row_to_run(row) for row in cur.fetchall())

    def list_overdue(self, *, now: datetime, limit: int = 100) -> tuple[Run, ...]:
        sql = (
            _RUN_COLS + " WHERE status IN ('created', 'ready', 'running', 'paused', 'waiting') "
            "AND deadline_at IS NOT NULL AND deadline_at <= %s "
            "ORDER BY deadline_at, id LIMIT %s"
        )
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (require_aware(now), limit))
            return tuple(_row_to_run(row) for row in cur.fetchall())

    def find_by_idempotency(self, project_id: ProjectId, idempotency_key: str) -> Run | None:
        sql = _RUN_COLS + " WHERE project_id = %s AND idempotency_key = %s"
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (project_id, idempotency_key))
            row = cur.fetchone()
            return None if row is None else _row_to_run(row)


class PostgresExecutionBundleRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, run_id: RunId) -> ExecutionBundle:
        sql = """
        SELECT run_id, spec_id, spec_digest, spec_document, workflow_definition,
               config_snapshot, config_digest, policy_digest, resource_pins, created_at
          FROM planner_execution.execution_bundles
         WHERE run_id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND, "execution bundle not found", details={"run_id": str(run_id)}
                )
            pins_raw = cast("Sequence[Mapping[str, Any]]", row[8] or ())
            pins = tuple(
                ResourcePin(
                    kind=str(p["kind"]),
                    key=str(p["key"]),
                    resource_version_id=ResourceVersionId(UUID(str(p["resource_version_id"]))),
                    digest=str(p["digest"]),
                )
                for p in pins_raw
            )
            return ExecutionBundle(
                run_id=RunId(cast("UUID", row[0])),
                spec_id=cast("str", row[1]),
                spec_digest=cast("str", row[2]),
                spec_document=cast("Mapping[str, Any]", row[3]),
                workflow_definition=cast("Mapping[str, Any]", row[4]),
                config_snapshot=cast("Mapping[str, Any]", row[5]),
                config_digest=cast("str", row[6]),
                policy_digest=cast("str", row[7]),
                resource_pins=pins,
                created_at=cast("datetime", row[9]),
            )

    def add(self, bundle: ExecutionBundle) -> None:
        sql = """
        INSERT INTO planner_execution.execution_bundles
            (run_id, spec_id, spec_digest, spec_document, workflow_definition,
             config_snapshot, config_digest, policy_digest, resource_pins, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        pins_json = [
            {
                "kind": p.kind,
                "key": p.key,
                "resource_version_id": str(p.resource_version_id),
                "digest": p.digest,
            }
            for p in bundle.resource_pins
        ]
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    bundle.run_id,
                    bundle.spec_id,
                    bundle.spec_digest,
                    to_jsonb(thaw_json(bundle.spec_document)),
                    to_jsonb(thaw_json(bundle.workflow_definition)),
                    to_jsonb(thaw_json(bundle.config_snapshot)),
                    bundle.config_digest,
                    bundle.policy_digest,
                    to_jsonb(pins_json),
                    require_aware(bundle.created_at),
                ),
            )


class PostgresRunTaskRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, task_id: TaskId) -> RunTask:
        with translated_cursor(self._conn) as cur:
            cur.execute(_TASK_COLS + " WHERE id = %s", (task_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(ErrorCode.NOT_FOUND, "run task not found", details={"task_id": str(task_id)})
            return _row_to_task(row)

    def add_many(self, tasks: Sequence[RunTask], edges: Sequence[RunTaskEdge]) -> None:
        task_sql = """
        INSERT INTO planner_execution.run_tasks
            (id, run_id, workspace_id, plan_id, revision_id, spec_entity_id, spec_entity_kind,
             display_key, position, kind, status, work_kind, profile, review_mode, review_profile,
             declared_write_scope, checks, task_digest, required_host_id, current_attempt_id,
             attempt_count, check_fix_rounds, review_rounds, fencing_epoch,
             carried_forward_from_task_id, output_digest, last_activity_at, row_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s)
        """
        edge_sql = """
        INSERT INTO planner_execution.run_task_edges
            (run_id, dependent_task_id, prerequisite_task_id, kind)
        VALUES (%s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            for t in tasks:
                cur.execute(
                    task_sql,
                    (
                        t.id,
                        t.run_id,
                        t.workspace_id,
                        t.plan_id,
                        t.revision_id,
                        t.spec_entity_id,
                        t.spec_entity_kind,
                        t.display_key,
                        t.position,
                        t.kind.value,
                        t.status.value,
                        t.work_kind,
                        t.profile,
                        t.review_mode,
                        t.review_profile,
                        None if t.declared_write_scope is None else to_jsonb(list(t.declared_write_scope)),
                        list(t.checks),
                        t.task_digest,
                        t.required_host_id,
                        t.current_attempt_id,
                        t.attempt_count,
                        t.check_fix_rounds,
                        t.review_rounds,
                        t.fencing_epoch,
                        t.carried_forward_from_task_id,
                        t.output_digest,
                        None if t.last_activity_at is None else require_aware(t.last_activity_at),
                        t.row_version,
                    ),
                )
            for edge in edges:
                cur.execute(
                    edge_sql,
                    (edge.run_id, edge.dependent_task_id, edge.prerequisite_task_id, edge.kind.value),
                )

    def save(self, task: RunTask, *, expected_version: int) -> None:
        sql = """
        UPDATE planner_execution.run_tasks
           SET status = %s, current_attempt_id = %s, attempt_count = %s,
               check_fix_rounds = %s, review_rounds = %s, fencing_epoch = %s,
               carried_forward_from_task_id = %s, output_digest = %s, required_host_id = %s,
               last_activity_at = %s, row_version = %s
         WHERE id = %s AND row_version = %s
         RETURNING id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    task.status.value,
                    task.current_attempt_id,
                    task.attempt_count,
                    task.check_fix_rounds,
                    task.review_rounds,
                    task.fencing_epoch,
                    task.carried_forward_from_task_id,
                    task.output_digest,
                    task.required_host_id,
                    None if task.last_activity_at is None else require_aware(task.last_activity_at),
                    task.row_version,
                    task.id,
                    expected_version,
                ),
            )
            if cur.fetchone() is None:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    f"task version conflict for {task.id}",
                    details={"kind": "run_task", "expected": expected_version},
                )

    def list_for_run(self, run_id: RunId) -> tuple[RunTask, ...]:
        with translated_cursor(self._conn) as cur:
            cur.execute(_TASK_COLS + " WHERE run_id = %s ORDER BY position, id", (run_id,))
            return tuple(_row_to_task(row) for row in cur.fetchall())

    def edges_for_run(self, run_id: RunId) -> tuple[RunTaskEdge, ...]:
        sql = """
        SELECT run_id, dependent_task_id, prerequisite_task_id, kind
          FROM planner_execution.run_task_edges
         WHERE run_id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (run_id,))
            return tuple(
                RunTaskEdge(
                    run_id=RunId(cast("UUID", row[0])),
                    dependent_task_id=TaskId(cast("UUID", row[1])),
                    prerequisite_task_id=TaskId(cast("UUID", row[2])),
                    kind=EdgeKind(cast("str", row[3])),
                )
                for row in cur.fetchall()
            )

    def list_stalled(self, *, cutoff: datetime, limit: int = 100) -> tuple[RunTask, ...]:
        sql = (
            _TASK_COLS + " WHERE status IN ('assigned', 'executing', 'checking', 'reviewing', 'integrating') "
            "AND last_activity_at IS NOT NULL AND last_activity_at <= %s "
            "ORDER BY last_activity_at, id LIMIT %s"
        )
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (require_aware(cutoff), limit))
            return tuple(_row_to_task(row) for row in cur.fetchall())

    def list_by_status(self, status: TaskStatus, *, limit: int = 500) -> tuple[RunTask, ...]:
        sql = _TASK_COLS + " WHERE status = %s ORDER BY last_activity_at DESC NULLS LAST, id LIMIT %s"
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (status.value, limit))
            return tuple(_row_to_task(row) for row in cur.fetchall())


class PostgresAttemptRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, attempt_id: AttemptId) -> Attempt:
        sql = """
        SELECT id, run_id, task_id, attempt_no, state, started_at, finished_at, output_digest, output_payload
          FROM planner_execution.attempts
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (attempt_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND, "attempt not found", details={"attempt_id": str(attempt_id)}
                )
            return Attempt(
                id=AttemptId(cast("UUID", row[0])),
                run_id=RunId(cast("UUID", row[1])),
                task_id=TaskId(cast("UUID", row[2])),
                attempt_no=int(row[3]),
                state=AttemptState(cast("str", row[4])),
                started_at=cast("datetime", row[5]),
                finished_at=cast("datetime | None", row[6]),
                output_digest=cast("str | None", row[7]),
                output_payload=cast("Mapping[str, Any] | None", row[8]),
            )

    def add(self, attempt: Attempt) -> None:
        sql = """
        INSERT INTO planner_execution.attempts
            (id, run_id, task_id, attempt_no, state, started_at, finished_at, output_digest, output_payload)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    attempt.id,
                    attempt.run_id,
                    attempt.task_id,
                    attempt.attempt_no,
                    attempt.state.value,
                    require_aware(attempt.started_at),
                    None if attempt.finished_at is None else require_aware(attempt.finished_at),
                    attempt.output_digest,
                    None if attempt.output_payload is None else to_jsonb(thaw_json(attempt.output_payload)),
                ),
            )

    def save(self, attempt: Attempt) -> None:
        sql = """
        UPDATE planner_execution.attempts
           SET state = %s, finished_at = %s, output_digest = %s, output_payload = %s
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    attempt.state.value,
                    None if attempt.finished_at is None else require_aware(attempt.finished_at),
                    attempt.output_digest,
                    None if attempt.output_payload is None else to_jsonb(thaw_json(attempt.output_payload)),
                    attempt.id,
                ),
            )

    def _row_to_stage(self, row: tuple[Any, ...]) -> AttemptStage:
        return AttemptStage(
            id=cast("UUID", row[0]),
            run_id=RunId(cast("UUID", row[1])),
            task_id=TaskId(cast("UUID", row[2])),
            attempt_id=AttemptId(cast("UUID", row[3])),
            stage_id=cast("str", row[4]),
            stage_type=cast("str", row[5]),
            round_no=int(row[6]),
            state=StageState(cast("str", row[7])),
            fencing_token=int(row[8]),
            started_at=cast("datetime", row[9]),
            finished_at=cast("datetime | None", row[10]),
            result_payload=cast("Mapping[str, Any] | None", row[11]),
            error_code=cast("str | None", row[12]),
            seq=int(row[13]),
            mode=cast("str", row[14]),
            outcome_kind=cast("str | None", row[15]),
            decision_id=cast("UUID | None", row[16]),
        )

    def get_stage(self, stage_id: UUID) -> AttemptStage:
        sql = """
        SELECT id, run_id, task_id, attempt_id, stage_id, stage_type, round_no, state,
               fencing_token, started_at, finished_at, result_payload, error_code,
               seq, mode, outcome_kind, decision_id
          FROM planner_execution.attempt_stages
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (stage_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND, "attempt stage not found", details={"stage_id": str(stage_id)}
                )
            return self._row_to_stage(row)

    def add_stage(self, stage: AttemptStage) -> None:
        sql = """
        INSERT INTO planner_execution.attempt_stages
            (id, run_id, task_id, attempt_id, stage_id, stage_type, round_no, state,
             fencing_token, started_at, finished_at, result_payload, error_code,
             seq, mode, outcome_kind, decision_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    stage.id,
                    stage.run_id,
                    stage.task_id,
                    stage.attempt_id,
                    stage.stage_id,
                    stage.stage_type,
                    stage.round_no,
                    stage.state.value,
                    stage.fencing_token,
                    require_aware(stage.started_at),
                    None if stage.finished_at is None else require_aware(stage.finished_at),
                    None if stage.result_payload is None else to_jsonb(thaw_json(stage.result_payload)),
                    stage.error_code,
                    stage.seq,
                    stage.mode,
                    stage.outcome_kind,
                    stage.decision_id,
                ),
            )

    def save_stage(self, stage: AttemptStage) -> None:
        sql = """
        UPDATE planner_execution.attempt_stages
           SET state = %s, finished_at = %s, result_payload = %s, error_code = %s,
               outcome_kind = %s
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    stage.state.value,
                    None if stage.finished_at is None else require_aware(stage.finished_at),
                    None if stage.result_payload is None else to_jsonb(thaw_json(stage.result_payload)),
                    stage.error_code,
                    stage.outcome_kind,
                    stage.id,
                ),
            )

    def list_stages(self, attempt_id: AttemptId) -> tuple[AttemptStage, ...]:
        sql = """
        SELECT id, run_id, task_id, attempt_id, stage_id, stage_type, round_no, state,
               fencing_token, started_at, finished_at, result_payload, error_code,
               seq, mode, outcome_kind, decision_id
          FROM planner_execution.attempt_stages
         WHERE attempt_id = %s
         ORDER BY seq, started_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (attempt_id,))
            return tuple(self._row_to_stage(row) for row in cur.fetchall())

    def list_stages_for_task(self, task_id: TaskId) -> tuple[AttemptStage, ...]:
        sql = """
        SELECT id, run_id, task_id, attempt_id, stage_id, stage_type, round_no, state,
               fencing_token, started_at, finished_at, result_payload, error_code,
               seq, mode, outcome_kind, decision_id
          FROM planner_execution.attempt_stages
         WHERE task_id = %s
         ORDER BY started_at, seq, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (task_id,))
            return tuple(self._row_to_stage(row) for row in cur.fetchall())


class PostgresAssignmentRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def _row_to_assignment(self, row: tuple[Any, ...]) -> Assignment:
        return Assignment(
            id=cast("UUID", row[0]),
            workspace_id=WorkspaceId(cast("UUID", row[1])),
            run_id=RunId(cast("UUID", row[2])),
            task_id=TaskId(cast("UUID", row[3])),
            attempt_id=AttemptId(cast("UUID", row[4])),
            worker_id=WorkerId(cast("UUID", row[5])),
            host_id=HostId(cast("UUID", row[6])),
            fencing_token=int(row[7]),
            state=AssignmentState(cast("str", row[8])),
            claimed_at=cast("datetime", row[9]),
            finished_at=cast("datetime | None", row[10]),
            row_version=int(row[11]),
        )

    def get(self, assignment_id: UUID) -> Assignment:
        sql = """
        SELECT id, workspace_id, run_id, task_id, attempt_id, worker_id, host_id,
               fencing_token, state, claimed_at, finished_at, row_version
          FROM planner_execution.assignments
         WHERE id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (assignment_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND, "assignment not found", details={"assignment_id": str(assignment_id)}
                )
            return self._row_to_assignment(row)

    def get_lease(self, assignment_id: UUID) -> AssignmentLease:
        sql = """
        SELECT assignment_id, fencing_token, heartbeat_at, expires_at
          FROM planner_execution.assignment_leases
         WHERE assignment_id = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (assignment_id,))
            row = cur.fetchone()
            if row is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND,
                    "assignment lease not found",
                    details={"assignment_id": str(assignment_id)},
                )
            return AssignmentLease(
                assignment_id=cast("UUID", row[0]),
                fencing_token=int(row[1]),
                heartbeat_at=cast("datetime", row[2]),
                expires_at=cast("datetime", row[3]),
            )

    def active_for_task(self, task_id: TaskId) -> Assignment | None:
        sql = """
        SELECT id, workspace_id, run_id, task_id, attempt_id, worker_id, host_id,
               fencing_token, state, claimed_at, finished_at, row_version
          FROM planner_execution.assignments
         WHERE task_id = %s AND state = 'active'
         LIMIT 1
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (task_id,))
            row = cur.fetchone()
            return None if row is None else self._row_to_assignment(row)

    def add(self, assignment: Assignment, lease: AssignmentLease) -> None:
        a_sql = """
        INSERT INTO planner_execution.assignments
            (id, workspace_id, run_id, task_id, attempt_id, worker_id, host_id,
             fencing_token, state, claimed_at, finished_at, row_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        l_sql = """
        INSERT INTO planner_execution.assignment_leases
            (assignment_id, fencing_token, heartbeat_at, expires_at)
        VALUES (%s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                a_sql,
                (
                    assignment.id,
                    assignment.workspace_id,
                    assignment.run_id,
                    assignment.task_id,
                    assignment.attempt_id,
                    assignment.worker_id,
                    assignment.host_id,
                    assignment.fencing_token,
                    assignment.state.value,
                    require_aware(assignment.claimed_at),
                    None if assignment.finished_at is None else require_aware(assignment.finished_at),
                    assignment.row_version,
                ),
            )
            cur.execute(
                l_sql,
                (
                    lease.assignment_id,
                    lease.fencing_token,
                    require_aware(lease.heartbeat_at),
                    require_aware(lease.expires_at),
                ),
            )

    def save(self, assignment: Assignment, *, expected_version: int) -> None:
        sql = """
        UPDATE planner_execution.assignments
           SET state = %s, finished_at = %s, row_version = %s
         WHERE id = %s AND row_version = %s
         RETURNING id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    assignment.state.value,
                    None if assignment.finished_at is None else require_aware(assignment.finished_at),
                    assignment.row_version,
                    assignment.id,
                    expected_version,
                ),
            )
            if cur.fetchone() is None:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    f"assignment version conflict for {assignment.id}",
                    details={"kind": "assignment", "expected": expected_version},
                )

    def update_lease(self, lease: AssignmentLease) -> None:
        sql = """
        UPDATE planner_execution.assignment_leases
           SET heartbeat_at = %s, expires_at = %s
         WHERE assignment_id = %s AND fencing_token = %s
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    require_aware(lease.heartbeat_at),
                    require_aware(lease.expires_at),
                    lease.assignment_id,
                    lease.fencing_token,
                ),
            )

    def expired_leases(
        self, now: datetime, *, limit: int = 100
    ) -> tuple[tuple[Assignment, AssignmentLease], ...]:
        sql = """
        SELECT a.id, a.workspace_id, a.run_id, a.task_id, a.attempt_id, a.worker_id, a.host_id,
               a.fencing_token, a.state, a.claimed_at, a.finished_at, a.row_version,
               l.assignment_id, l.fencing_token, l.heartbeat_at, l.expires_at
          FROM planner_execution.assignments a
          JOIN planner_execution.assignment_leases l ON l.assignment_id = a.id
         WHERE a.state = 'active' AND l.expires_at <= %s
         ORDER BY l.expires_at, a.id
         LIMIT %s
         FOR UPDATE OF a SKIP LOCKED
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (require_aware(now), limit))
            out: list[tuple[Assignment, AssignmentLease]] = []
            for row in cur.fetchall():
                a = self._row_to_assignment(row[:12])
                lease = AssignmentLease(
                    assignment_id=cast("UUID", row[12]),
                    fencing_token=int(row[13]),
                    heartbeat_at=cast("datetime", row[14]),
                    expires_at=cast("datetime", row[15]),
                )
                out.append((a, lease))
            return tuple(out)


class PostgresDecisionRecordRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def add(self, record: DecisionRecord) -> None:
        sql = """
        INSERT INTO planner_execution.decision_records
            (id, run_id, task_id, expected_state_version, action, advance_rule, stage_id,
             round_no, reason_codes, blocking_code, decided_at, decision_payload,
             attempt_id, resulting_state_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(
                sql,
                (
                    record.id,
                    record.run_id,
                    record.task_id,
                    record.expected_state_version,
                    record.action,
                    record.advance_rule,
                    record.stage_id,
                    record.round_no,
                    list(record.reason_codes),
                    record.blocking_code,
                    require_aware(record.decided_at),
                    to_jsonb(thaw_json(record.decision_payload)),
                    record.attempt_id,
                    record.resulting_state_version,
                ),
            )

    def list_for_task(self, task_id: TaskId) -> tuple[DecisionRecord, ...]:
        sql = """
        SELECT id, run_id, task_id, expected_state_version, action, advance_rule, stage_id,
               round_no, reason_codes, blocking_code, decided_at, decision_payload,
               attempt_id, resulting_state_version
          FROM planner_execution.decision_records
         WHERE task_id = %s
         ORDER BY COALESCE(resulting_state_version, expected_state_version), decided_at, id
        """
        with translated_cursor(self._conn) as cur:
            cur.execute(sql, (task_id,))
            return tuple(
                DecisionRecord(
                    id=cast("UUID", row[0]),
                    run_id=RunId(cast("UUID", row[1])),
                    task_id=TaskId(cast("UUID", row[2])),
                    expected_state_version=int(row[3]),
                    action=cast("str", row[4]),
                    advance_rule=cast("str", row[5]),
                    stage_id=cast("str | None", row[6]),
                    round_no=None if row[7] is None else int(row[7]),
                    reason_codes=tuple(cast("Sequence[str]", row[8] or ())),
                    blocking_code=cast("str | None", row[9]),
                    decided_at=cast("datetime", row[10]),
                    decision_payload=cast("Mapping[str, Any]", row[11] or {}),
                    attempt_id=None if row[12] is None else AttemptId(cast("UUID", row[12])),
                    resulting_state_version=None if row[13] is None else int(row[13]),
                )
                for row in cur.fetchall()
            )
