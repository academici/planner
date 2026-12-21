"""Worker claim, lease heartbeat, stage execution, release, and context finalization routes.

Every route in this module enforces ``require_worker_token`` so assignment-scoped tokens
can never invoke worker claim/heartbeat/lifecycle endpoints (HTTP 403 FORBIDDEN).

Request/response payloads align with ``orch-worker`` wire DTOs
(``crates/orch-worker/src/protocol.rs``) while remaining compatible with explicit
``run_id`` / flat ``fencing_token`` callers.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid5
from zlib import crc32

from ai_core.canonical import CanonicalError  # pyright: ignore[reportMissingTypeStubs]

from planner.application_bus.client import EmbeddedClient
from planner.application_bus.context import AuthBasis
from planner.application_bus.ports import IdempotencyReceipt, IdempotencyStore
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.live_attempts import get_attempt_live_broker
from planner.entrypoints.api.request_context import request_meta
from planner.entrypoints.api.versioning import check_worker_version
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, PreconditionFailed, ValidationFailed
from planner.kernel.ids import (
    AttemptId,
    ContextManifestId,
    FileVersionId,
    HostId,
    ProjectId,
    RunId,
    ScopeId,
    TaskId,
    WorkerId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.path_globs import covers
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.access.public import (
    RbacAuthorizer,
    TokenPepperSource,
    TokenSecret,
    effective_permissions,
    extend_assignment_tokens,
    issue_assignment_token,
    parse_secret,
    revoke_assignment_tokens,
    worker_credential_current,
)
from planner.modules.artifacts import public as artifacts
from planner.modules.context.public import (
    BlockType,
    BudgetClass,
    DraftBlockInput,
    ManifestState,
    PhaseBSubmission,
    StoredContextManifest,
    assemble_context_draft,
    canonical_json_digest,
    finalize_context_manifest,
    get_context_manifest,
)
from planner.modules.execution.public import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_TASK_STATUSES,
    AdvanceDecision,
    Assignment,
    AssignmentLease,
    AssignmentRepository,
    AssignmentState,
    Attempt,
    AttemptRepository,
    AttemptStage,
    AttemptState,
    DecisionRecord,
    DecisionRecordRepository,
    ExecutionBundle,
    ExecutionBundleRepository,
    InboxRepository,
    ReviewVerdict,
    Run,
    RunRepository,
    RunStatus,
    RunTask,
    RunTaskRepository,
    StageState,
    TaskStatus,
    advance_task,
    begin_stage,
    canonical_digest,
    claim_assignment,
    complete_run_if_terminal,
    finalize_stage_context,
    heartbeat_assignment,
    record_review_verdict,
    record_stage_result,
    recover_interrupted_task,
    schedule_ready_tasks,
    thaw_json,
)
from planner.modules.planning.ports import RevisionRepository
from planner.modules.workspace import public as workspace
from planner.platform.config.store import ConfigStore, ScopeTree

__all__ = ["build_worker_routes"]

_IDEMPOTENCY_TTL = timedelta(hours=24)
_AGENT_STAGE_TYPES = frozenset({"agent_step", "agent_review", "advisor_consult"})
_DEFAULT_CONTEXT_TOTAL_LIMIT = 50_000
_DEFAULT_HOST_MAX_BYTES = 262_144
_DEFAULT_HOST_MAX_WORK_PATHS = 64
_DEFAULT_ASSIGNMENT_PERMISSIONS = frozenset(
    {
        "project.read",
        "plan.read",
        "run.read",
        "context.read",
        "file.read",
        "policy.read",
        "memory.read",
        "lesson.read",
        "ext.read",
        "runtime.read",
        "step.note",
    }
)
_ORCH_WORKER_SECRET_RE = re.compile(r"skm_((?:live_)?[a-z2-7]{8})_([A-Za-z0-9_-]{43})(?:_([0-9a-f]{8}))?")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_LOWER_HEX_RE = re.compile(r"^[0-9a-f]+$")
_VALID_GIT_MODES = frozenset({"100644", "100755", "120000"})

_OUTCOME_KIND_TO_STAGE_STATE: Mapping[str, StageState] = {
    "success": StageState.SUCCEEDED,
    "accepted": StageState.SUCCEEDED,
    "verdict_green": StageState.SUCCEEDED,
    "verdict_attention": StageState.SUCCEEDED,
    "verdict_red": StageState.SUCCEEDED,
    "manual_pending": StageState.SUCCEEDED,
    "cancelled": StageState.CANCELLED,
    "runtime_error": StageState.FAILED,
    "checks_failed": StageState.FAILED,
    "checks_error": StageState.FAILED,
    "checks_unknown": StageState.FAILED,
    "not_acceptable": StageState.FAILED,
    "result_invalid": StageState.FAILED,
    "outcome_unknown": StageState.FAILED,
    "tree_changed": StageState.FAILED,
}

_V1_HOST_STATUS: Mapping[str, str] = {
    "included": "ok",
    "ok": "ok",
    "missing": "missing",
    "unreadable": "unreadable",
    "too_large": "too_large",
    "denied": "denied",
    "skipped_duplicate": "skipped_duplicate",
}


@dataclass(frozen=True, slots=True)
class _ParsedClaim:
    fencing_token: int
    attempt_id: UUID | None = None
    worker_id: UUID | None = None


def _json_body(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid JSON body") from None
    if not isinstance(parsed, dict):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Request body must be a JSON object")
    return cast("dict[str, Any]", parsed)


def _uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID string", details={"field": field}
        )
    try:
        return UUID(value)
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID", details={"field": field}
        ) from None


def _int_field(value: object, field: str, *, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{field} must be an integer >= {minimum}",
            details={"field": field},
        )
    return value


def _extract_claim(body: Mapping[str, Any], assignment_id: UUID) -> _ParsedClaim:
    raw_claim = body.get("claim")
    if isinstance(raw_claim, Mapping):
        claim = cast("Mapping[str, Any]", raw_claim)
        claim_assign = _uuid(claim.get("assignment_id"), "claim.assignment_id")
        if claim_assign != assignment_id:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "claim.assignment_id does not match URL assignment_id",
                details={"field": "claim.assignment_id"},
            )
        attempt_id = _uuid(claim.get("attempt_id"), "claim.attempt_id")
        worker_id = _uuid(claim.get("worker_id"), "claim.worker_id")
        fencing = _int_field(claim.get("fencing_token"), "claim.fencing_token")
        return _ParsedClaim(fencing_token=fencing, attempt_id=attempt_id, worker_id=worker_id)
    if raw_claim is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "claim must be a JSON object",
            details={"field": "claim"},
        )
    fencing = _int_field(body.get("fencing_token"), "fencing_token")
    return _ParsedClaim(fencing_token=fencing)


def _check_claim_binding(parsed: _ParsedClaim, assignment: Assignment) -> None:
    if parsed.worker_id is not None and parsed.worker_id != assignment.worker_id:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "claim.worker_id does not match assignment worker_id",
            details={"assignment_id": str(assignment.id)},
        )
    if parsed.attempt_id is not None and parsed.attempt_id != assignment.attempt_id:
        raise Conflict(
            ErrorCode.LEASE_LOST,
            "claim.attempt_id does not match assignment attempt_id",
            details={"assignment_id": str(assignment.id)},
        )


def _check_worker_uow_access(
    app: App,
    uow: UnitOfWork,
    basis: AuthBasis,
    *,
    workspace_id: UUID,
    worker_id: UUID,
) -> None:
    RbacAuthorizer(app.clock).admit_basis(uow, basis)
    grant = basis.actor.grant
    if grant is None or grant.kind != "worker":
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker token required")
    if grant.worker_id is not None and grant.worker_id != worker_id:
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker token is bound to a different worker")
    if not worker_credential_current(uow, grant.token_id, worker_id, now=app.clock.now()):
        raise Forbidden(ErrorCode.FORBIDDEN, "Worker credential is not current for this worker")
    if "worker.claim" not in effective_permissions(uow, basis.actor, ScopeId(workspace_id)):
        raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires worker.claim")


def _worker_request_digest(operation: str, payload: Mapping[str, Any]) -> str:
    try:
        return canonical_json_digest({"operation": operation, "dto": dict(payload)})
    except CanonicalError as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, str(exc)) from None


def _idempotency_lookup(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
) -> JsonObject | None:
    if meta.idempotency_key is None:
        return None
    receipt = uow.repo(IdempotencyStore).get(
        workspace_id, basis.actor.principal_id, operation, meta.idempotency_key
    )
    if receipt is None:
        return None
    if receipt.request_digest != req_digest:
        raise Conflict(
            ErrorCode.IDEMPOTENCY_KEY_REUSED,
            "Idempotency-Key reused with a different request payload",
            details={"operation": operation},
        )
    return dict(receipt.result)


def _idempotency_store(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
    result: JsonObject,
    now: datetime,
) -> None:
    if meta.idempotency_key is None:
        return
    uow.repo(IdempotencyStore).put(
        IdempotencyReceipt(
            workspace_id=workspace_id,
            principal_id=basis.actor.principal_id,
            operation=operation,
            key=meta.idempotency_key,
            request_digest=req_digest,
            result=result,
            created_at=now,
            expires_at=now + _IDEMPOTENCY_TTL,
        )
    )


def _find_workflow_stage(workflow: Mapping[str, Any], stage_id: str) -> Mapping[str, Any] | None:
    raw_stages = workflow.get("stages", ())
    if not isinstance(raw_stages, Sequence):
        return None
    for item in cast("Sequence[object]", raw_stages):
        if isinstance(item, Mapping):
            stage_map = cast("Mapping[str, Any]", item)
            if stage_map.get("id") == stage_id:
                return stage_map
    return None


def _decision_to_instruction(
    decision: AdvanceDecision | DecisionRecord,
    workflow: Mapping[str, Any],
    task: RunTask,
) -> dict[str, Any]:
    if decision.action == "run_stage" and decision.stage_id is not None:
        stage_def = _find_workflow_stage(workflow, decision.stage_id) or {}
        stage_type = stage_def.get("stage_type")
        round_no = decision.round_no if decision.round_no is not None else 1
        params = stage_def.get("params")
        return {
            "kind": "run_stage",
            "stage_id": decision.stage_id,
            "stage_type": str(stage_type) if isinstance(stage_type, str) else None,
            "mode": "retry" if round_no > 1 else "normal",
            "round_no": round_no,
            "params": dict(cast("Mapping[str, Any]", params)) if isinstance(params, Mapping) else {},
            "input_digest": task.task_digest,
        }
    if decision.action in {"wait", "wait_for", "await_decision", "block"}:
        return {
            "kind": "release",
            "release_reason": decision.blocking_code or decision.action,
        }
    return {
        "kind": "release",
        "release_reason": decision.action,
    }


def _task_wire_summary(task: RunTask) -> dict[str, Any]:
    scope = (
        None
        if task.declared_write_scope is None
        else [{"mount": r["mount"], "pattern": r["pattern"]} for r in task.declared_write_scope]
    )
    return {
        "id": str(task.id),
        "task_id": str(task.id),
        "run_id": str(task.run_id),
        "workspace_id": str(task.workspace_id),
        "display_key": task.display_key,
        "kind": task.kind.value,
        "status": task.status.value,
        "work_kind": task.work_kind,
        "profile": task.profile,
        "review_mode": task.review_mode,
        "review_profile": task.review_profile,
        "declared_write_scope": scope,
        "checks": list(task.checks),
        "task_digest": task.task_digest,
        "attempt_count": task.attempt_count,
        "fencing_epoch": task.fencing_epoch,
        "row_version": task.row_version,
    }


def _select_candidate_work(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    explicit_run: Run | None,
    host_id: HostId,
    explicit_task_id: TaskId | None,
    now: datetime,
) -> tuple[Run, TaskId] | None:
    if explicit_run is not None:
        if explicit_task_id is not None:
            return explicit_run, explicit_task_id
        ready = schedule_ready_tasks(uow, run_id=explicit_run.id, limit=1, now=now, host_id=host_id)
        return (explicit_run, ready[0]) if ready else None

    active_runs = [
        run
        for run in uow.repo(RunRepository).list_active(limit=200)
        if run.workspace_id == workspace_id
        and run.status is RunStatus.RUNNING
        and not run.emergency_stopped
        and (run.deadline_at is None or now < run.deadline_at)
    ]
    active_runs.sort(key=lambda r: (r.created_at, str(r.id)))
    for candidate_run in active_runs:
        ready = schedule_ready_tasks(uow, run_id=candidate_run.id, limit=1, now=now, host_id=host_id)
        if ready:
            return candidate_run, ready[0]
    return None


def _compute_finalization_digest_from_request(
    *,
    manifest_id: str,
    estimator_id: str,
    draft_digest: str,
    host_meta: Sequence[Mapping[str, Any]],
    selection: Mapping[str, Any],
    rendered_prompt_digest: str,
) -> str:
    host_blocks: list[dict[str, Any]] = []
    for hm in host_meta:
        raw_status = str(hm.get("status", "missing"))
        host_blocks.append(
            {
                "request_id": str(hm.get("request_id", "")),
                "status": _V1_HOST_STATUS.get(raw_status, raw_status),
                "resolved_path": hm.get("resolved_path"),
                "text_digest": hm.get("text_digest"),
                "size_bytes": hm.get("size_bytes"),
                "tokens_estimate": hm.get("tokens_estimate"),
            }
        )
    raw_included = selection.get("included", [])
    included_refs: list[str] = []
    if isinstance(raw_included, Sequence) and not isinstance(raw_included, (str, bytes)):
        for entry in cast("Sequence[object]", raw_included):
            if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
                seq_entry = cast("Sequence[object]", entry)
                if len(seq_entry) >= 1:
                    included_refs.append(str(seq_entry[0]))
            elif isinstance(entry, str):
                included_refs.append(entry)
    raw_excluded = selection.get("excluded", [])
    excluded: list[dict[str, Any]] = []
    if isinstance(raw_excluded, Sequence) and not isinstance(raw_excluded, (str, bytes)):
        for entry in cast("Sequence[object]", raw_excluded):
            if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
                seq_entry = cast("Sequence[object]", entry)
                if len(seq_entry) >= 2:
                    excluded.append({"source_ref": str(seq_entry[0]), "reason": str(seq_entry[1])})
            elif isinstance(entry, Mapping):
                m = cast("Mapping[str, Any]", entry)
                excluded.append(
                    {"source_ref": str(m.get("source_ref", "")), "reason": str(m.get("reason", ""))}
                )
    digest_payload: dict[str, Any] = {
        "schema_version": "v1",
        "kind": "context_finalization",
        "manifest_id": manifest_id,
        "estimator_id": estimator_id,
        "draft_digest": draft_digest,
        "host_blocks": host_blocks,
        "included_refs": included_refs,
        "excluded": excluded,
        "total_tokens_estimate": int(selection.get("total_tokens", 0)),
        "prompt_digest": rendered_prompt_digest,
    }
    return canonical_json_digest(digest_payload)


def _strip_host_block_text(rows: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    cleaned: list[dict[str, Any]] = []
    for row in rows:
        item = {
            "request_id": row.get("request_id"),
            "status": row.get("status"),
            "resolved_path": row.get("resolved_path"),
            "text_digest": row.get("text_digest"),
            "size_bytes": row.get("size_bytes"),
            "tokens_estimate": row.get("tokens_estimate"),
            "research_query_ids": list(cast("Sequence[Any]", row.get("research_query_ids") or ())),
        }
        cleaned.append(item)
    return tuple(cleaned)


def _normalize_worker_heartbeat_body(body: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(body)
    raw_caps = normalized.get("capabilities")
    if isinstance(raw_caps, Mapping):
        caps = dict(cast("Mapping[str, Any]", raw_caps))
        if "planner_version" not in caps and "skm_version" in caps:
            caps["planner_version"] = caps.pop("skm_version")
        normalized["capabilities"] = caps
    return normalized


async def _worker_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    body = _json_body(await request.body())
    normalized_body = _normalize_worker_heartbeat_body(body)
    try:
        cmd = workspace.RecordWorkerHeartbeat.from_json(normalized_body)
    except ValueError as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, str(exc)) from None
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        client = app.client(actor=basis.actor, surface=Surface.API)
        if isinstance(client, EmbeddedClient):
            client = client.for_request(meta, auth_basis=basis)
        res = cast("Any", client.dispatch(cmd))
        return cast("dict[str, Any]", res.to_json())

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _claim_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    body = _json_body(await request.body())
    raw_settings = getattr(request.app.state, "settings", None)
    if isinstance(raw_settings, Mapping):
        settings_map = cast("Mapping[str, Any]", raw_settings)
        raw_min: object = settings_map.get("execution.worker.min_version") or settings_map.get(
            "api.min_client_version"
        )
    else:
        raw_min = None
    minimum = str(raw_min) if raw_min is not None else "0.1.0"
    check_worker_version(body.get("worker_version"), minimum)
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        worker_id = WorkerId(_uuid(body.get("worker_id"), "worker_id"))
        host_id = HostId(_uuid(body.get("host_id"), "host_id"))
        raw_workspace = body.get("workspace_id")
        raw_run = body.get("run_id")
        if raw_workspace is None and raw_run is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "workspace_id or run_id must be a UUID string",
                details={"field": "workspace_id"},
            )
        explicit_workspace_id = (
            WorkspaceId(_uuid(raw_workspace, "workspace_id")) if raw_workspace is not None else None
        )
        explicit_run_id = RunId(_uuid(raw_run, "run_id")) if raw_run is not None else None
        raw_task = body.get("task_id")
        explicit_task_id = TaskId(_uuid(raw_task, "task_id")) if raw_task is not None else None
        if explicit_task_id is not None and explicit_run_id is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "run_id is required when task_id is explicitly specified",
                details={"field": "run_id"},
            )
        raw_ttl = body.get("lease_ttl_seconds", 300)
        ttl = _int_field(raw_ttl, "lease_ttl_seconds", minimum=1)
        now = app.clock.now()

        req_digest = _worker_request_digest("execution.claim_assignment", body)

        with app.uow_factory(meta, readonly=False) as uow:
            explicit_run: Run | None = None
            if explicit_run_id is not None:
                explicit_run = uow.repo(RunRepository).get(explicit_run_id)
                if explicit_workspace_id is not None and explicit_run.workspace_id != explicit_workspace_id:
                    raise ValidationFailed(
                        ErrorCode.INVALID_REFERENCE,
                        "run_id does not belong to workspace_id",
                        details={"field": "run_id"},
                    )
                workspace_id = explicit_run.workspace_id
            else:
                assert explicit_workspace_id is not None  # noqa: S101
                workspace_id = explicit_workspace_id

            _check_worker_uow_access(app, uow, basis, workspace_id=workspace_id, worker_id=worker_id)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.claim_assignment",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            candidate = _select_candidate_work(
                uow,
                workspace_id=workspace_id,
                explicit_run=explicit_run,
                host_id=host_id,
                explicit_task_id=explicit_task_id,
                now=now,
            )
            if candidate is None:
                return {"outcome": "nothing_to_claim"}, False

            chosen_run, chosen_task_id = candidate
            assignment, lease, attempt, claimed_task = claim_assignment(
                uow,
                run_id=chosen_run.id,
                task_id=chosen_task_id,
                worker_id=worker_id,
                host_id=host_id,
                ids=app.ids,
                now=now,
                lease_ttl_seconds=ttl,
            )
            decision, decision_record, advanced_task = advance_task(
                uow,
                run_id=chosen_run.id,
                task_id=claimed_task.id,
                ids=app.ids,
                now=now,
            )
            bundle = uow.repo(ExecutionBundleRepository).get(chosen_run.id)
            instruction = _decision_to_instruction(decision, bundle.workflow_definition, advanced_task)
            renew_every = max(1, ttl // 3)
            result: JsonObject = {
                "assignment_id": str(assignment.id),
                "attempt_id": str(attempt.id),
                "task_id": str(advanced_task.id),
                "run_id": str(assignment.run_id),
                "worker_id": str(assignment.worker_id),
                "host_id": str(assignment.host_id),
                "fencing_token": assignment.fencing_token,
                "lease_expires_at": lease.expires_at.isoformat(),
                "lease_ttl_seconds": ttl,
                "renew_every_seconds": renew_every,
                "state": assignment.state.value,
                "decision_id": str(decision_record.id),
                "instruction": instruction,
                "task": _task_wire_summary(advanced_task),
                "reaped": [],
            }
            _idempotency_store(
                uow,
                workspace_id=workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.claim_assignment",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


async def _assignment_heartbeat(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    ttl = _int_field(body.get("lease_ttl_seconds", 300), "lease_ttl_seconds", minimum=1)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)
            lease = heartbeat_assignment(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                now=app.clock.now(),
                lease_ttl_seconds=ttl,
            )
            extend_assignment_tokens(
                uow,
                assignment_id=assignment_id,
                expires_at=lease.expires_at,
                now=app.clock.now(),
            )
            run = uow.repo(RunRepository).get(assignment.run_id)
            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            cancel_requested = (
                run.emergency_stopped
                or run.status not in ACTIVE_RUN_STATUSES
                or task.status is TaskStatus.CANCELLED
            )
            uow.commit()
            return {
                "lease_expires_at": lease.expires_at.isoformat(),
                "cancel_requested": cancel_requested,
                "snapshot_requested": False,
                "refusal": None,
                "next": None,
                "assignment_id": str(lease.assignment_id),
                "fencing_token": lease.fencing_token,
                "heartbeat_at": lease.heartbeat_at.isoformat(),
                "expires_at": lease.expires_at.isoformat(),
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


def _refresh_decision_after_heartbeat_if_needed(
    uow: UnitOfWork,
    *,
    assignment: Assignment,
    task: RunTask,
    stage_id: str,
    round_no: int,
    decision_id: UUID | None,
    app: App,
    now: datetime,
) -> None:
    """Re-run authoritative ``advance_task`` if a heartbeat bumped ``task.row_version`` before stage start."""
    if decision_id is not None:
        return
    if task.status not in {TaskStatus.ASSIGNED, TaskStatus.EXECUTING}:
        return
    open_inbox = [
        req for req in uow.repo(InboxRepository).list_open_for_run(task.run_id) if req.task_id == task.id
    ]
    if open_inbox:
        return
    attempt_repo = uow.repo(AttemptRepository)
    attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
    if any(s.state is StageState.RUNNING for s in attempt_stages):
        return

    decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
    if not decisions:
        advance_task(uow, run_id=assignment.run_id, task_id=task.id, ids=app.ids, now=now)
        return

    latest = decisions[-1]
    expected_post = (
        latest.resulting_state_version
        if latest.resulting_state_version is not None
        else latest.expected_state_version + 1
    )
    if (
        latest.attempt_id == assignment.attempt_id
        and latest.action == "run_stage"
        and latest.stage_id == stage_id
        and (latest.round_no if latest.round_no is not None else 1) == round_no
        and task.row_version != expected_post
        and not any(s.decision_id == latest.id for s in attempt_repo.list_stages_for_task(task.id))
        and not any(s.finished_at is not None and s.finished_at > latest.decided_at for s in attempt_stages)
    ):
        advance_task(uow, run_id=assignment.run_id, task_id=task.id, ids=app.ids, now=now)


def _parse_runtime_token_secret(raw: object) -> TokenSecret:
    """Validate and parse a per-step runtime token secret (``planner_*`` or ``orch-worker`` ``skm_*``)."""
    if raw is None:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            "runtime_token_secret is required for agent stages",
            details={"field": "runtime_token_secret"},
        )
    if not isinstance(raw, str) or not raw:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "runtime_token_secret must be a non-empty string",
            details={"field": "runtime_token_secret"},
        )
    try:
        return parse_secret(raw)
    except ValidationFailed:
        pass
    match = _ORCH_WORKER_SECRET_RE.fullmatch(raw)
    if match is not None:
        prefix, random, checksum = match.group(1), match.group(2), match.group(3)
        if prefix.startswith("live_"):
            body = f"skm_{prefix}_{random}"
            expected = f"{crc32(body.encode('ascii')) & 0xFFFFFFFF:08x}"
            if checksum is not None and hmac.compare_digest(checksum, expected):
                return TokenSecret(prefix=prefix, random=random)
        elif checksum is None:
            return TokenSecret(prefix=prefix, random=random)
    raise ValidationFailed(
        ErrorCode.SCHEMA_INVALID,
        "invalid runtime_token_secret",
        details={"field": "runtime_token_secret"},
    )


def _positive_config_int(config: Mapping[str, Any], key: str, *, default: int) -> int:
    raw = config.get(key)
    if type(raw) is int and raw >= 1:
        return raw
    return default


def _resolve_agent_role(stage_type: str, stage_def: Mapping[str, Any] | None) -> str:
    if stage_def is not None:
        raw_role = stage_def.get("role")
        if isinstance(raw_role, str) and raw_role.strip():
            return raw_role.strip()
    if stage_type == "agent_review":
        return "reviewer"
    if stage_type == "advisor_consult":
        return "advisor"
    return "executor"


def _resolve_run_checks_metadata(
    uow: UnitOfWork,
    *,
    run: Run,
    task: RunTask,
    stage: AttemptStage | None = None,
) -> list[dict[str, Any]]:
    """Return check specifications from the plan revision matching ``task.checks``."""
    if not task.checks or run.revision_id is None:
        return []
    rev_doc = uow.repo(RevisionRepository).get_document(run.revision_id)
    raw_checks = rev_doc.get("checks")
    by_full_key: dict[str, dict[str, Any]] = {}
    if isinstance(raw_checks, list):
        for entry in raw_checks:
            if not isinstance(entry, Mapping):
                continue
            key = str(entry.get("key", "")).strip()
            owner = str(entry.get("owner", "")).strip()
            if not key:
                continue
            full_key = f"{owner}:{key}" if owner else key
            info: dict[str, Any] = {
                "check_key": full_key,
                "check_spec_id": str(entry["id"]),
                "key": key,
                "owner": owner,
                "kind": str(entry.get("kind", "command")),
                "title": entry.get("title"),
                "definition": entry.get("definition"),
            }
            by_full_key[full_key] = info
            by_full_key.setdefault(key, info)
    resolved: list[dict[str, Any]] = []
    for chk_key in task.checks:
        matched = by_full_key.get(chk_key)
        if matched is not None:
            info = {**matched, "check_key": chk_key}
            if stage is not None:
                info["check_execution_id"] = str(uuid5(stage.id, chk_key))
                info["round_no"] = stage.round_no
            resolved.append(info)
        else:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, f"Missing frozen check {chk_key}")
    return resolved


def _bind_worker_checks(
    payload: dict[str, Any], stage: AttemptStage, prepared: list[dict[str, Any]]
) -> dict[str, Any]:
    """Bind the Rust results to the server's frozen list, never to client-provided keys."""
    results = payload.get("results")
    if (
        "checks" in payload
        or not isinstance(results, list)
        or type(payload.get("round_no")) is not int
        or payload["round_no"] != stage.round_no
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "Expected one results array for the current checks round"
        )
    pending = {c["check_execution_id"]: c for c in prepared}
    checks: list[dict[str, Any]] = []
    for value in cast("list[Any]", results):
        if not isinstance(value, dict):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid worker check")
        result = cast("dict[str, Any]", value)
        raw_exec_id = result.get("check_execution_id")
        check = pending.pop(raw_exec_id, None) if isinstance(raw_exec_id, str) else None
        if check is None or result.get("check_spec_id") != check["check_spec_id"]:
            raise ValidationFailed(ErrorCode.INVALID_REFERENCE, "Foreign, duplicated or stale check result")
        exit_code = result.get("exit_code")
        bad_exit = exit_code is not None and (type(exit_code) is not int or exit_code != 0)
        if result.get("state") == "passed" and (
            bad_exit or payload.get("tree_changed") is True or payload.get("worktree_dirty") is True
        ):
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE, "Cannot pass checks on failure or a changed tree"
            )
        checks.append(
            {
                "check_key": check["check_key"],
                "check_execution_id": check["check_execution_id"],
                "check_spec_id": check["check_spec_id"],
                "outcome": result.get("state"),
            }
        )
    if pending:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Incomplete worker check results")
    return {**payload, "checks": checks}


@dataclass(frozen=True)
class _ReviewTarget:
    digest: str
    members: list[dict[str, Any]]
    authors: frozenset[str]


def _review_target(uow: UnitOfWork, task: RunTask) -> _ReviewTarget:
    """Derive the review input from the accepted unit outputs or this item's own execution."""
    prefix = task.display_key.removesuffix("#gate") + "/"
    candidates = [task]
    if task.kind.value == "item_gate":
        candidates = sorted(
            (
                t
                for t in uow.repo(RunTaskRepository).list_for_run(task.run_id)
                if t.display_key.startswith(prefix) and t.kind.value == "unit"
            ),
            key=lambda t: t.display_key,
        )
    members: list[dict[str, Any]] = []
    authors: set[str] = set()
    attempts = uow.repo(AttemptRepository)
    for candidate in candidates:
        if (
            candidate.current_attempt_id is None
            or not candidate.output_digest
            or (candidate.id != task.id and candidate.status is not TaskStatus.ACCEPTED)
        ):
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE, f"Missing candidate for {candidate.display_key}"
            )
        attempt = attempts.get(candidate.current_attempt_id)
        sealed = next(
            (
                out
                for out in reversed(_extract_sealed_outputs(attempt))
                if out.get("manifest_digest") == candidate.output_digest
            ),
            None,
        )
        if sealed is None:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Review requires a sealed candidate")
        stages = attempts.list_stages(attempt.id)
        source = next(
            (
                st
                for st in stages
                if str(st.id) == sealed["stage_record_id"]
                and st.stage_type == "agent_step"
                and st.state is StageState.SUCCEEDED
                and st.outcome_kind == "success"
            ),
            None,
        )
        session = (source.result_payload or {}).get("session_ref") if source else None
        if not isinstance(session, str) or not session.strip():
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE, "Missing author session_ref for independent review"
            )
        authors.add(session.strip())
        members.append(
            {
                "task": candidate.display_key,
                "digest": candidate.output_digest,
                "mounts": sealed["manifest"]["mounts"],
                "checks": list(candidate.checks),
            }
        )
    if not members:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Empty review target")
    digest = members[0]["digest"] if len(members) == 1 else str(canonical_digest(members))
    return _ReviewTarget(digest, members, frozenset(authors))


def _validate_review(payload: Mapping[str, Any], target: _ReviewTarget) -> int:
    freshness = payload.get("freshness")
    if (
        not isinstance(freshness, Mapping)
        or cast("Mapping[str, Any]", freshness).get("tree_digest") != target.digest
    ):
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Review target changed or is missing")
    session = payload.get("session_ref")
    if not isinstance(session, str) or not session.strip() or session.strip() in target.authors:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "An independent reviewer session is required")
    findings = payload.get("findings")
    if not isinstance(findings, list):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Review findings must be an array")
    blockers = 0
    for entry in cast("list[Any]", findings):
        if not isinstance(entry, Mapping) or cast("Mapping[str, Any]", entry).get("severity") not in {
            "minor",
            "info",
            "suggestion",
        }:
            blockers += 1
    if payload.get("verdict") == "green" and blockers:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Green review contains blocking findings")
    return blockers


def _validate_plan_paths(task: RunTask, bundle: ExecutionBundle, manifest: Mapping[str, Any]) -> None:
    if task.plan_id is None:
        return
    if task.kind.value not in {"item", "unit"} or task.work_kind in {"review", "research"}:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Read-only task cannot seal output")
    exclusions = bundle.config_snapshot.get("planner.excluded_paths", {}).get(
        task.display_key.split("/")[0], ()
    )
    for entry in manifest["changed_paths"]:
        mount = entry["mount"]
        try:
            path = _decode_and_validate_raw_path(entry["path_bytes"]).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid UTF-8 plan path") from exc
        allowed = task.declared_write_scope is None or any(
            row["mount"] == mount and covers(path, row["pattern"]) for row in task.declared_write_scope
        )
        forbidden = any(covers(path, rule.removeprefix(mount + ":")) for rule in exclusions)
        if not allowed or forbidden:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, f"Outside plan write scope: {mount}:{path}")


def _build_task_contract_text(bundle: ExecutionBundle, task: RunTask, stage_type: str | None = None) -> str:
    spec_doc = thaw_json(bundle.spec_document)
    raw_tasks: object = (
        cast("Mapping[str, Any]", spec_doc).get("tasks") if isinstance(spec_doc, Mapping) else None
    )
    spec_title: str | None = None
    spec_instruction: str | None = None
    if isinstance(raw_tasks, list):
        for entry_obj in cast("list[object]", raw_tasks):
            if not isinstance(entry_obj, Mapping):
                continue
            entry = cast("Mapping[str, Any]", entry_obj)
            if entry.get("task_key") == task.display_key or entry.get("id") == str(task.id):
                raw_title = entry.get("title")
                raw_instr = entry.get("instruction_text") or entry.get("description")
                if stage_type in {"agent_review", "agent_step"}:
                    for step in entry.get("steps", ()):
                        if step.get("kind") == stage_type and step.get("instruction_text"):
                            raw_instr = step["instruction_text"]
                            break
                spec_title = (
                    str(raw_title).strip() if isinstance(raw_title, str) and raw_title.strip() else None
                )
                spec_instruction = (
                    str(raw_instr).strip() if isinstance(raw_instr, str) and raw_instr.strip() else None
                )
                break
    lines = [
        f"Task: {task.display_key}",
        f"Kind: {task.kind.value} ({task.work_kind})",
        f"Profile: {task.profile}",
    ]
    if spec_title:
        lines.append(f"Title: {spec_title}")
    if spec_instruction:
        lines.append(f"Instructions:\n{spec_instruction}")
    if task.declared_write_scope:
        scope_text = ", ".join(f"{item['mount']}:{item['pattern']}" for item in task.declared_write_scope)
        lines.append(f"Write Scope: {scope_text}")
    if task.checks:
        lines.append(f"Checks: {', '.join(task.checks)}")
    return "\n".join(lines)


def _manifest_to_context_draft(
    manifest: StoredContextManifest,
    block_titles: Mapping[str, str],
) -> dict[str, Any]:
    """Build wire ``orch_context::ContextDraft`` matching ``orch-context`` Phase-B deserialization."""
    doc = manifest.manifest_document
    raw_blocks = cast("Sequence[Mapping[str, Any]]", doc.get("blocks", ()))
    wire_blocks: list[dict[str, Any]] = []
    for row in raw_blocks:
        ref = str(row["block_ref"])
        wire_blocks.append(
            {
                "ordinal": int(row["ordinal"]),
                "block_type": str(row["block_type"]),
                "budget_class": str(row["budget_class"]),
                "mandatory": bool(row["mandatory"]),
                "source_kind": str(row["source_kind"]),
                "source_ref": str(row["source_ref"]),
                "source_version": row.get("source_version"),
                "trust": str(row["trust"]),
                "atomic_group": row.get("atomic_group"),
                "title": block_titles.get(ref, ""),
                "content": manifest.block_texts.get(ref, ""),
                "content_digest": str(row["content_digest"]),
                "tokens_estimate": int(row["tokens_estimate"]),
                "reason": str(row["reason"]),
            }
        )
    raw_budgets = cast("Mapping[str, Mapping[str, Any]]", doc.get("budgets", {}))
    skills_trace = dict(cast("Mapping[str, Any]", doc.get("skills_trace", {})))
    return {
        "manifest_id": str(manifest.id),
        "blocks": wire_blocks,
        "conditional": [],
        "excluded": [],
        "host_inputs": list(cast("Sequence[Any]", doc.get("host_inputs", ()))),
        "templates": {},
        "prompt_plan": {},
        "variables": {},
        "budget": {
            "total_limit": manifest.total_limit,
            "class_limits": {
                cls_name: raw_budgets.get(cls_name, {}).get("limit")
                for cls_name in ("core", "task", "supporting", "retrieval")
            },
            "skills_budget": int(skills_trace.get("skills_budget", 0)),
            "estimator_id": manifest.estimator_id,
        },
        "resume": None,
        "skills_trace": skills_trace,
        "diagnostics": [],
        "draft_digest": manifest.draft_digest,
        "repo_max_files": int(skills_trace.get("repo_max_files", 8)),
    }


def _prepare_agent_stage_step(  # noqa: PLR0913 -- explicit pinned step preparation inputs
    app: App,
    uow: UnitOfWork,
    *,
    basis: AuthBasis,
    run: Run,
    bundle: ExecutionBundle,
    task: RunTask,
    assignment: Assignment,
    lease: AssignmentLease,
    stage: AttemptStage,
    stage_def: Mapping[str, Any] | None,
    runtime_secret: TokenSecret,
    now: datetime,
) -> dict[str, Any]:
    """Prepare a valid ``BeginStageStep`` with step-scoped token and pinned Phase-A context manifest."""
    step_id = app.ids.new_id()
    role = _resolve_agent_role(stage.stage_type, stage_def)
    profile_name = (
        task.review_profile if stage.stage_type == "agent_review" and task.review_profile else task.profile
    )
    config_snapshot = thaw_json(bundle.config_snapshot)
    total_limit = _positive_config_int(
        config_snapshot, "context.total_limit", default=_DEFAULT_CONTEXT_TOTAL_LIMIT
    )
    max_bytes = _positive_config_int(
        config_snapshot, "context.host_inputs.max_bytes", default=_DEFAULT_HOST_MAX_BYTES
    )
    max_work_paths = _positive_config_int(
        config_snapshot, "context.work_paths.max", default=_DEFAULT_HOST_MAX_WORK_PATHS
    )

    revoke_assignment_tokens(uow, assignment_id=assignment.id, by=basis.actor.principal_id, now=now)
    token_view = issue_assignment_token(
        uow,
        worker=basis.actor,
        secret=runtime_secret,
        run_scope_id=run.scope_id,
        assignment_id=assignment.id,
        step_id=step_id,
        expires_at=lease.expires_at,
        permissions=_DEFAULT_ASSIGNMENT_PERMISSIONS,
        pepper=app.gateways.get(TokenPepperSource).pepper(),
        now=now,
    )

    contract = _build_task_contract_text(bundle, task, stage.stage_type)
    if stage.stage_type == "agent_review" and task.plan_id is not None:
        target = _review_target(uow, task)
        contract += f"\nReview target: {target.digest}\nCandidates: {json.dumps(target.members)}"
        contract += "\nReturn freshness.tree_digest matching this target, session_ref, verdict and findings."
    draft_inputs = (
        DraftBlockInput(
            block_type=BlockType.ROLE_CONTRACT,
            budget_class=BudgetClass.CORE,
            mandatory=True,
            source_kind="workflow",
            source_ref=f"stage:{stage.stage_id}",
            source_version=bundle.spec_digest,
            trust="system",
            text=f"Role: {role}\nStage: {stage.stage_id} ({stage.stage_type})\nRound: {stage.round_no}",
            reason="mandatory",
        ),
        DraftBlockInput(
            block_type=BlockType.TASK_CONTRACT,
            budget_class=BudgetClass.TASK,
            mandatory=True,
            source_kind="execution_spec",
            source_ref=f"task:{task.id}",
            source_version=task.task_digest,
            trust="project",
            text=contract,
            reason="mandatory",
        ),
    )
    manifest = assemble_context_draft(
        uow,
        manifest_id=ContextManifestId(app.ids.new_id()),
        workspace_id=assignment.workspace_id,
        project_id=run.project_id,
        blocks=draft_inputs,
        host_inputs=(),
        total_limit=total_limit,
        plan_id=run.plan_id,
        revision_id=run.revision_id,
        run_id=assignment.run_id,
        task_id=assignment.task_id,
        attempt_id=assignment.attempt_id,
        created_at=now,
    )
    block_titles = {
        "d:0": "Role Contract",
        "d:1": f"Task {task.display_key}",
    }
    draft_wire = _manifest_to_context_draft(manifest, block_titles)

    raw_params = stage_def.get("params") if stage_def is not None else None
    params: Mapping[str, Any] = (
        cast("Mapping[str, Any]", raw_params) if isinstance(raw_params, Mapping) else {}
    )
    runtime_id = str(params["runtime_id"]) if isinstance(params.get("runtime_id"), str) else None
    model_id = str(params["model_id"]) if isinstance(params.get("model_id"), str) else None
    effort = str(params["effort"]) if isinstance(params.get("effort"), str) else None

    step_payload: dict[str, Any] = {
        "step_id": str(step_id),
        "role": role,
        "context": {
            "manifest_id": str(manifest.id),
            "estimator_id": manifest.estimator_id,
            "host_limits": {
                "max_bytes": max_bytes,
                "max_work_paths": max_work_paths,
            },
            "draft": draft_wire,
            "store_host_content": False,
        },
        "permissions": {
            "write_scope": [
                {"mount": str(item["mount"]), "pattern": str(item["pattern"])}
                for item in (task.declared_write_scope or ())
            ],
            "token_permissions": sorted(token_view.permissions or ()),
        },
        "route_snapshot": {
            "role": role,
            "profile": profile_name,
            "runtime_id": runtime_id,
            "model_id": model_id,
            "effort": effort,
        },
        "runtime_token": {
            "token_id": str(token_view.token_id),
            "prefix": token_view.prefix,
            "expires_at": (
                token_view.expires_at.isoformat()
                if token_view.expires_at is not None
                else lease.expires_at.isoformat()
            ),
        },
    }
    if runtime_id is not None:
        step_payload["runtime_id"] = runtime_id
    if model_id is not None:
        step_payload["model_id"] = model_id
    if effort is not None:
        step_payload["effort"] = effort
    return step_payload


async def _start_stage(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    stage_id = str(body.get("stage_id", "")).strip()
    if not stage_id:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "stage_id is required", details={"field": "stage_id"}
        )
    raw_stage_type = body.get("stage_type")
    explicit_stage_type = str(raw_stage_type).strip() if isinstance(raw_stage_type, str) else ""
    round_no = _int_field(body.get("round_no", 1), "round_no", minimum=1)
    raw_dec = body.get("decision_id")
    decision_id = _uuid(raw_dec, "decision_id") if raw_dec is not None else None
    raw_runtime_secret = body.get("runtime_token_secret")
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool, int]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.begin_stage", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.begin_stage",
                req_digest=req_digest,
            )
            if replayed is not None:
                status_code = 200 if replayed.get("outcome") == "already_completed" else 201
                return dict(replayed), True, status_code

            bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
            stage_def = _find_workflow_stage(bundle.workflow_definition, stage_id)
            resolved_stage_type = explicit_stage_type
            if not resolved_stage_type:
                if stage_def is None or not isinstance(stage_def.get("stage_type"), str):
                    raise PreconditionFailed(
                        ErrorCode.INVALID_TRANSITION,
                        f"stage_id {stage_id!r} not found in workflow definition",
                        details={"stage_id": stage_id},
                    )
                resolved_stage_type = str(stage_def["stage_type"])

            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            run = uow.repo(RunRepository).get(assignment.run_id)
            lease = assign_repo.get_lease(assignment_id)

            # Duplicate BeginStage for an already-completed (attempt, stage_id, round_no) with valid fencing.
            attempt_repo = uow.repo(AttemptRepository)
            attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
            completed_match = next(
                (
                    s
                    for s in reversed(attempt_stages)
                    if s.stage_id == stage_id and s.round_no == round_no and s.state is StageState.SUCCEEDED
                ),
                None,
            )
            if (
                completed_match is not None
                and assignment.state is AssignmentState.ACTIVE
                and assignment.fencing_token == parsed_claim.fencing_token
                and task.fencing_epoch == parsed_claim.fencing_token
                and now < lease.expires_at
                and task.current_attempt_id == assignment.attempt_id
            ):
                decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
                latest_dec = decisions[-1] if decisions else None
                next_inst: JsonObject = (
                    _decision_to_instruction(latest_dec, bundle.workflow_definition, task)
                    if latest_dec is not None
                    else {"kind": "release", "release_reason": "completed"}
                )
                prior_outcome: JsonObject = (
                    cast("JsonObject", thaw_json(completed_match.result_payload))
                    if completed_match.result_payload is not None
                    else {}
                )
                already_result: JsonObject = {
                    "outcome": "already_completed",
                    "stage_record_id": str(completed_match.id),
                    "already_completed": True,
                    "prior_outcome": prior_outcome,
                    "prior_outcome_kind": completed_match.outcome_kind,
                    "next": next_inst,
                }
                _idempotency_store(
                    uow,
                    workspace_id=assignment.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.begin_stage",
                    req_digest=req_digest,
                    result=already_result,
                    now=now,
                )
                uow.commit()
                return dict(already_result), False, 200

            runtime_secret: TokenSecret | None = None
            if resolved_stage_type in _AGENT_STAGE_TYPES:
                runtime_secret = _parse_runtime_token_secret(raw_runtime_secret)

            _refresh_decision_after_heartbeat_if_needed(
                uow,
                assignment=assignment,
                task=task,
                stage_id=stage_id,
                round_no=round_no,
                decision_id=decision_id,
                app=app,
                now=now,
            )

            stage = begin_stage(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                stage_id=stage_id,
                stage_type=resolved_stage_type,
                round_no=round_no,
                ids=app.ids,
                now=now,
                decision_id=decision_id,
            )
            result: JsonObject = {
                "outcome": "ready",
                "stage_record_id": str(stage.id),
                "already_completed": False,
                "assignment_id": str(assignment_id),
                "attempt_id": str(stage.attempt_id),
                "stage_id": stage.stage_id,
                "stage_type": stage.stage_type,
                "round_no": stage.round_no,
                "state": stage.state.value,
                "fencing_token": stage.fencing_token,
                **(
                    {
                        "checks": cast(
                            "JsonValue",
                            _resolve_run_checks_metadata(uow, run=run, task=task, stage=stage),
                        )
                    }
                    if resolved_stage_type == "run_checks"
                    else {}
                ),
                **(
                    {
                        "step": _prepare_agent_stage_step(
                            app,
                            uow,
                            basis=basis,
                            run=run,
                            bundle=bundle,
                            task=task,
                            assignment=assignment,
                            lease=lease,
                            stage=stage,
                            stage_def=stage_def,
                            runtime_secret=runtime_secret,
                            now=now,
                        )
                    }
                    if runtime_secret is not None
                    else {}
                ),
            }
            _idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.begin_stage",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False, 201

    payload, replayed, status_code = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=status_code, headers=headers)


def _encode_b64url_unpadded(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_and_validate_raw_path(b64: str) -> bytes:
    if not b64 or len(b64) % 4 == 1 or _B64URL_RE.fullmatch(b64) is None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "changed_path path_bytes must be canonical unpadded base64url",
            details={"field": "manifest.changed_paths"},
        )
    padded = b64 + ("=" * ((-len(b64)) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "invalid base64url encoding in changed_path",
            details={"field": "manifest.changed_paths"},
        ) from None
    if _encode_b64url_unpadded(raw) != b64:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "non-canonical unpadded base64url encoding in changed_path",
            details={"field": "manifest.changed_paths"},
        )
    if not raw or b"\x00" in raw:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "raw path must be non-empty and free of NUL bytes",
            details={"field": "manifest.changed_paths"},
        )
    for segment in raw.split(b"/"):
        if not segment or segment in {b".", b".."}:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "raw path contains invalid segment",
                details={"field": "manifest.changed_paths"},
            )
    return raw


def _require_manifest_str(obj: Mapping[str, Any], key: str, *, context: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{context} missing '{key}'",
            details={"field": f"manifest.{key}"},
        )
    return value


def _validate_git_oid(oid: str, oid_len: int, *, field: str) -> None:
    if len(oid) != oid_len or _LOWER_HEX_RE.fullmatch(oid) is None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"invalid git object id {oid!r}",
            details={"field": field},
        )


def _parse_output_mounts(
    raw_mounts: object,
) -> tuple[list[tuple[str, str, str, str, str, str]], dict[str, str]]:
    if not isinstance(raw_mounts, list):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "output manifest missing mounts array",
            details={"field": "manifest.mounts"},
        )
    mounts: list[tuple[str, str, str, str, str, str]] = []
    formats: dict[str, str] = {}
    for item in cast("list[object]", raw_mounts):
        if not isinstance(item, Mapping):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "output mount entry must be an object",
                details={"field": "manifest.mounts"},
            )
        m_obj = cast("Mapping[str, Any]", item)
        mount = _require_manifest_str(m_obj, "mount", context="output mount")
        repository_id = _require_manifest_str(m_obj, "repository_id", context="output mount")
        object_format = _require_manifest_str(m_obj, "object_format", context="output mount")
        base_commit = _require_manifest_str(m_obj, "base_commit", context="output mount")
        head_commit = _require_manifest_str(m_obj, "head_commit", context="output mount")
        tree_sha = _require_manifest_str(m_obj, "tree_sha", context="output mount")
        if object_format == "sha1":
            oid_len = 40
        elif object_format == "sha256":
            oid_len = 64
        else:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"invalid mount object_format {object_format!r}",
                details={"field": "manifest.mounts"},
            )
        for oid in (base_commit, head_commit, tree_sha):
            _validate_git_oid(oid, oid_len, field="manifest.mounts")
        if mount in formats:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"duplicate mount {mount!r} in output manifest",
                details={"field": "manifest.mounts"},
            )
        formats[mount] = object_format
        mounts.append((mount, repository_id, object_format, base_commit, head_commit, tree_sha))
    mounts.sort(key=lambda row: row[0])
    return mounts, formats


def _validate_path_fingerprint(fingerprint: str, oid_len: int) -> None:
    if fingerprint == "absent":
        return
    mode, sep, oid = fingerprint.partition(" ")
    if not sep or mode not in _VALID_GIT_MODES:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"invalid mode/oid fingerprint {fingerprint!r}",
            details={"field": "manifest.changed_paths"},
        )
    _validate_git_oid(oid, oid_len, field="manifest.changed_paths")


def _parse_output_changed_paths(
    raw_changed: object,
    formats: Mapping[str, str],
) -> dict[str, dict[bytes, str]]:
    if not isinstance(raw_changed, list):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "output manifest missing changed_paths array",
            details={"field": "manifest.changed_paths"},
        )
    entries: dict[str, dict[bytes, str]] = {mount: {} for mount in formats}
    for item in cast("list[object]", raw_changed):
        if not isinstance(item, Mapping):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "changed_path entry must be an object",
                details={"field": "manifest.changed_paths"},
            )
        p_obj = cast("Mapping[str, Any]", item)
        mount = _require_manifest_str(p_obj, "mount", context="changed_path")
        fmt = formats.get(mount)
        if fmt is None:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"changed_path references unknown mount {mount!r}",
                details={"field": "manifest.changed_paths"},
            )
        oid_len = 40 if fmt == "sha1" else 64
        path_b64 = _require_manifest_str(p_obj, "path_bytes", context="changed_path")
        raw_path = _decode_and_validate_raw_path(path_b64)
        fingerprint = _require_manifest_str(p_obj, "fingerprint", context="changed_path")
        pairs: list[tuple[bytes, str]] = [(raw_path, fingerprint)]
        raw_old = p_obj.get("old_path_bytes")
        if raw_old is not None:
            if not isinstance(raw_old, str) or not raw_old:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "changed_path old_path_bytes must be a non-empty string",
                    details={"field": "manifest.changed_paths"},
                )
            pairs.append((_decode_and_validate_raw_path(raw_old), "absent"))
        mount_entries = entries[mount]
        for raw_name, fp in pairs:
            _validate_path_fingerprint(fp, oid_len)
            if raw_name in mount_entries:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    "duplicate raw path in output manifest",
                    details={"field": "manifest.changed_paths"},
                )
            mount_entries[raw_name] = fp
    return entries


def _compute_output_tree_digest(manifest: Mapping[str, Any]) -> str:
    """Compute canonical ``skm-output-v2`` ``tree_digest`` matching ``orch-worker``."""
    algorithm = manifest.get("algorithm")
    if not isinstance(algorithm, str) or not algorithm:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "output manifest missing algorithm",
            details={"field": "manifest.algorithm"},
        )
    if algorithm != "skm-output-v2":
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"unsupported output manifest algorithm {algorithm!r}",
            details={"field": "manifest.algorithm"},
        )
    mounts, formats = _parse_output_mounts(manifest.get("mounts"))
    entries = _parse_output_changed_paths(manifest.get("changed_paths"), formats)
    payload_mounts: list[list[Any]] = []
    for mount, repository_id, object_format, base_commit, head_commit, tree_sha in mounts:
        path_rows = [
            [_encode_b64url_unpadded(raw_name), fp] for raw_name, fp in sorted(entries[mount].items())
        ]
        payload_mounts.append(
            [mount, repository_id, object_format, base_commit, head_commit, tree_sha, path_rows]
        )
    canonical = json.dumps(
        [algorithm, payload_mounts],
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _validate_output_manifest(raw_manifest: object) -> tuple[dict[str, Any], str, str]:
    if not isinstance(raw_manifest, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "manifest must be a JSON object",
            details={"field": "manifest"},
        )
    manifest = dict(cast("Mapping[str, Any]", raw_manifest))
    if manifest.get("patch_file_version_id") is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "patch evidence must be a staged blob",
            details={"field": "manifest.patch_file_version_id"},
        )
    expected_tree_digest = _compute_output_tree_digest(manifest)
    supplied_tree_digest = manifest.get("tree_digest")
    if supplied_tree_digest is not None and supplied_tree_digest != expected_tree_digest:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "output tree digest differs from its raw paths and mounts",
            details={"field": "manifest.tree_digest", "expected": expected_tree_digest},
        )
    manifest.setdefault("tree_digest", expected_tree_digest)
    manifest_digest = canonical_json_digest(manifest)
    return manifest, expected_tree_digest, manifest_digest


def _publish_staged_patch(  # noqa: PLR0913 -- explicit staged patch publication inputs
    app: App,
    uow: UnitOfWork,
    *,
    basis: AuthBasis,
    meta: RequestMeta,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    assignment_id: UUID,
    raw_patch: Mapping[str, Any],
    now: datetime,
) -> FileVersionId:
    raw_blob = raw_patch.get("staged_blob")
    if not isinstance(raw_blob, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "patch missing staged_blob",
            details={"field": "patch.staged_blob"},
        )
    filename = raw_patch.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "patch.filename must be a non-empty string",
            details={"field": "patch.filename"},
        )
    media_type = raw_patch.get("media_type")
    if not isinstance(media_type, str) or not media_type.strip():
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "patch.media_type must be a non-empty string",
            details={"field": "patch.media_type"},
        )
    staged = artifacts.consume_staged_blob(
        uow,
        ref=dict(cast("Mapping[str, Any]", raw_blob)),
        workspace_id=workspace_id,
        request_id=meta.request_id,
        now=now,
    )
    effective_cfg = app.config.effective(
        uow.repo(ConfigStore),
        uow.repo(ScopeTree),
        ScopeRef(ScopeKind.PROJECT, ScopeId(project_id)),
    )
    safety = artifacts.scan_staged_blob(
        app.gateways,
        staged,
        filename.strip(),
        artifacts.build_safety_rules(effective_cfg),
        declared_media_type=media_type.strip(),
        origin=artifacts.FileOrigin.EVIDENCE,
    )
    default_cls = artifacts.Classification(str(effective_cfg.get("artifacts.default_classification")))
    classification = default_cls if safety.verdict() == "ok" else artifacts.Classification.RESTRICTED
    registered = artifacts.register_file_version(
        uow,
        workspace_id=workspace_id,
        project_id=project_id,
        title=f"Patch for {assignment_id}",
        origin=artifacts.FileOrigin.EVIDENCE,
        staged=staged,
        original_filename=filename.strip(),
        media_type=media_type.strip(),
        source=artifacts.VersionSource("generated", f"assignment:{assignment_id}", now),
        classification=classification,
        safety=safety,
        created_by=basis.actor.principal_id,
        ids=app.ids,
        now=now,
    )
    return FileVersionId(UUID(str(registered["file_version_id"])))


def _extract_sealed_outputs(attempt: Attempt) -> list[dict[str, Any]]:
    if not isinstance(attempt.output_payload, Mapping):
        return []
    raw_sealed = attempt.output_payload.get("sealed_outputs")
    if not isinstance(raw_sealed, Sequence) or isinstance(raw_sealed, (str, bytes)):
        return []
    return [
        cast("dict[str, Any]", thaw_json(item))
        for item in cast("Sequence[object]", raw_sealed)
        if isinstance(item, Mapping)
    ]


def _extract_stage_output_refs(
    body: Mapping[str, Any],
    result_payload: Mapping[str, Any] | None,
) -> tuple[str | None, object]:
    body_digest_raw = body.get("output_digest")
    if body_digest_raw is not None and (not isinstance(body_digest_raw, str) or not body_digest_raw):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "output_digest must be a non-empty string",
            details={"field": "output_digest"},
        )
    payload_digest_raw = result_payload.get("output_digest") if result_payload is not None else None
    if payload_digest_raw is not None and (not isinstance(payload_digest_raw, str) or not payload_digest_raw):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "outcome.output_digest must be a non-empty string",
            details={"field": "output_digest"},
        )
    if (
        body_digest_raw is not None
        and payload_digest_raw is not None
        and body_digest_raw != payload_digest_raw
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Body output_digest does not match outcome output_digest",
            details={"field": "output_digest"},
        )
    output_digest: str | None = body_digest_raw if body_digest_raw is not None else payload_digest_raw

    body_output_id: object = body.get("output_id")
    payload_output_id: object = result_payload.get("output_id") if result_payload is not None else None
    if (
        body_output_id is not None
        and payload_output_id is not None
        and _uuid(body_output_id, "output_id") != _uuid(payload_output_id, "output_id")
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Body output_id does not match outcome output_id",
            details={"field": "output_id"},
        )
    raw_output_id: object = body_output_id if body_output_id is not None else payload_output_id
    return output_digest, raw_output_id


def _resolve_sealed_output_digest(attempt: Attempt, raw_output_id: object, stage_id: UUID) -> str:
    parsed_id = str(_uuid(raw_output_id, "output_id"))
    for entry in reversed(_extract_sealed_outputs(attempt)):
        if entry.get("output_id") == parsed_id and entry.get("stage_record_id") == str(stage_id):
            digest = entry.get("manifest_digest")
            if isinstance(digest, str) and digest:
                return digest
    raise ValidationFailed(
        ErrorCode.INVALID_REFERENCE,
        "output_id does not match a sealed output for this attempt",
        details={"field": "output_id", "output_id": parsed_id},
    )


def _preserve_sealed_outputs(
    attempt_repo: AttemptRepository,
    attempt_id: AttemptId,
    sealed_outputs: Sequence[Mapping[str, Any]],
) -> None:
    attempt = attempt_repo.get(attempt_id)
    merged: dict[str, Any] = (
        cast("dict[str, Any]", thaw_json(attempt.output_payload))
        if isinstance(attempt.output_payload, Mapping)
        else {}
    )
    merged["sealed_outputs"] = [dict(item) for item in sealed_outputs]
    latest_id = sealed_outputs[-1].get("output_id")
    if isinstance(latest_id, str) and latest_id:
        merged["latest_output_id"] = latest_id
    attempt_repo.save(replace(attempt, output_payload=merged))


async def _seal_output(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    stage_record_id = _uuid(body.get("stage_record_id"), "stage_record_id")
    raw_step_id = body.get("step_id")
    step_id = _uuid(raw_step_id, "step_id") if raw_step_id is not None else None
    raw_source = body.get("source")
    if not isinstance(raw_source, str) or not raw_source.strip():
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "source must be a non-empty string",
            details={"field": "source"},
        )
    source = raw_source.strip()
    manifest_doc, tree_digest, manifest_digest = _validate_output_manifest(body.get("manifest"))
    raw_patch = body.get("patch")
    if raw_patch is not None and not isinstance(raw_patch, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "patch must be a JSON object or null",
            details={"field": "patch"},
        )
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.seal_output", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.seal_output",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            lease = assign_repo.get_lease(assignment_id)
            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            run = uow.repo(RunRepository).get(assignment.run_id)
            if (
                assignment.state is not AssignmentState.ACTIVE
                or assignment.fencing_token != parsed_claim.fencing_token
                or task.fencing_epoch != parsed_claim.fencing_token
                or now >= lease.expires_at
                or task.current_attempt_id != assignment.attempt_id
                or task.status in TERMINAL_TASK_STATUSES
            ):
                raise Conflict(ErrorCode.LEASE_LOST, "Stale fencing_token or inactive assignment")

            attempt_repo = uow.repo(AttemptRepository)
            stage = attempt_repo.get_stage(stage_record_id)
            if stage.attempt_id != assignment.attempt_id or stage.fencing_token != parsed_claim.fencing_token:
                raise Conflict(
                    ErrorCode.LEASE_LOST,
                    "stage_record_id does not belong to the fenced assignment",
                    details={"stage_record_id": str(stage_record_id)},
                )
            if stage.state is not StageState.RUNNING:
                raise Conflict(
                    ErrorCode.VERSION_CONFLICT,
                    "cannot seal output for a non-running stage",
                    details={"stage_record_id": str(stage_record_id), "state": stage.state.value},
                )

            if run.status is not RunStatus.RUNNING:
                raise PreconditionFailed(ErrorCode.RUN_NOT_ACTIVE, "Cannot seal output on an inactive run")
            if task.plan_id is not None:
                if stage.stage_type != "agent_step":
                    raise PreconditionFailed(
                        ErrorCode.NOT_ACCEPTABLE, "Only implementation may seal plan output"
                    )
                _validate_plan_paths(task, uow.repo(ExecutionBundleRepository).get(run.id), manifest_doc)
            patch_fv_id: FileVersionId | None = None
            if isinstance(raw_patch, Mapping):
                patch_fv_id = _publish_staged_patch(
                    app,
                    uow,
                    basis=basis,
                    meta=meta,
                    workspace_id=assignment.workspace_id,
                    project_id=run.project_id,
                    assignment_id=assignment_id,
                    raw_patch=cast("Mapping[str, Any]", raw_patch),
                    now=now,
                )

            attempt = attempt_repo.get(assignment.attempt_id)
            existing_payload: dict[str, Any] = (
                cast("dict[str, Any]", thaw_json(attempt.output_payload))
                if isinstance(attempt.output_payload, Mapping)
                else {}
            )
            sealed_outputs = _extract_sealed_outputs(attempt)
            output_id = str(app.ids.new_id())
            sealed_outputs.append(
                {
                    "output_id": output_id,
                    "seq": len(sealed_outputs) + 1,
                    "stage_record_id": str(stage_record_id),
                    "step_id": None if step_id is None else str(step_id),
                    "source": source,
                    "tree_digest": tree_digest,
                    "manifest_digest": manifest_digest,
                    "manifest": manifest_doc,
                    "patch_file_version_id": None if patch_fv_id is None else str(patch_fv_id),
                    "sealed_at": now.isoformat(),
                }
            )
            existing_payload["sealed_outputs"] = sealed_outputs
            existing_payload["latest_output_id"] = output_id
            attempt_repo.save(
                replace(
                    attempt,
                    output_digest=manifest_digest,
                    output_payload=existing_payload,
                )
            )

            result: JsonObject = {
                "output_id": output_id,
                "manifest_digest": manifest_digest,
                "seq": len(sealed_outputs),
            }
            _idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.seal_output",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=201, headers=headers)


def _resolve_stage_result_state(body: Mapping[str, Any], outcome_kind: str | None) -> StageState:
    raw_state = body.get("state")
    if raw_state is not None:
        try:
            return StageState(str(raw_state))
        except ValueError:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid stage state {raw_state!r}") from None
    if outcome_kind is not None:
        mapped = _OUTCOME_KIND_TO_STAGE_STATE.get(outcome_kind)
        if mapped is not None:
            return mapped
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid outcome_kind {outcome_kind!r}",
            details={"field": "outcome_kind"},
        )
    return StageState.SUCCEEDED


def _validate_stage_proof(
    uow: UnitOfWork,
    *,
    stage: AttemptStage,
    state: StageState,
    task: RunTask,
    attempt: Attempt,
    payload: dict[str, Any] | None,
    output_digest: str | None,
    output_id: object,
) -> tuple[dict[str, Any] | None, str | None, int | None]:
    """Resolve server-owned evidence before recording a worker outcome in the fenced transaction."""
    if payload is not None and ("sealed_outputs" in payload or "latest_output_id" in payload):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Reserved output metadata")
    if output_id is not None:
        sealed = _resolve_sealed_output_digest(attempt, output_id, stage.id)
        if output_digest is not None and output_digest != sealed:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "output_digest does not match sealed output_id",
                details={"field": "output_digest", "expected": sealed},
            )
        output_digest = sealed
    succeeded = state is StageState.SUCCEEDED
    planned = task.plan_id is not None
    if (
        planned
        and succeeded
        and stage.stage_type == "agent_step"
        and output_id is None
        and (
            task.work_kind in {"code", "docs", "config", "test"} or task.declared_write_scope or output_digest
        )
    ):
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Planned writer must seal its output first")
    if payload is not None:
        for flag in ("tree_changed", "worktree_dirty"):
            if flag in payload and payload[flag] is not None and not isinstance(payload[flag], bool):
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"{flag} must be a boolean",
                    details={"field": flag},
                )
        if succeeded and (payload.get("tree_changed") is True or payload.get("worktree_dirty") is True):
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE,
                "Cannot accept stage result on a dirty or changed tree",
            )
    if stage.stage_type == "run_checks":
        if payload is not None and "checks" in payload:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "Client-supplied checks are forbidden on worker run_checks results",
                details={"field": "checks"},
            )
        if (payload and "results" in payload) or (planned and succeeded and task.checks):
            run = uow.repo(RunRepository).get(task.run_id)
            payload = _bind_worker_checks(
                payload or {}, stage, _resolve_run_checks_metadata(uow, run=run, task=task, stage=stage)
            )
    if planned and succeeded and stage.stage_type == "agent_review":
        target = _review_target(uow, task)
        return payload, target.digest, _validate_review(payload or {}, target)
    if stage.stage_type in {"phase_gate", "acceptance_gate", "plan_acceptance"}:
        if output_digest is not None:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Gate cannot replace candidate")
        if succeeded and (payload or {}).get("accepted") is not True:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Gate requires explicit acceptance")
    return payload, output_digest, None


async def _stage_result(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    stage_record_id = _uuid(request.path_params.get("stage_record_id"), "stage_record_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    if "stage_record_id" in body:
        body_stage_id = _uuid(body.get("stage_record_id"), "stage_record_id")
        if body_stage_id != stage_record_id:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "Body stage_record_id does not match URL stage_record_id",
                details={"field": "stage_record_id"},
            )
    raw_outcome_kind = body.get("outcome_kind")
    outcome_kind = str(raw_outcome_kind) if isinstance(raw_outcome_kind, str) else None
    stage_state = _resolve_stage_result_state(body, outcome_kind)
    raw_payload: object = body["outcome"] if "outcome" in body else body.get("result_payload")
    if raw_payload is not None and not isinstance(raw_payload, Mapping):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "outcome / result_payload must be a JSON object")
    result_payload: dict[str, Any] | None = (
        dict(cast("Mapping[str, Any]", raw_payload)) if isinstance(raw_payload, Mapping) else None
    )
    output_digest, raw_output_id = _extract_stage_output_refs(body, result_payload)
    error_code = cast("str | None", body.get("error_code"))
    if error_code is None and result_payload is not None:
        raw_err = result_payload.get("error_code")
        if isinstance(raw_err, str) and raw_err:
            error_code = raw_err
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.record_stage_result",
            {"assignment_id": str(assignment_id), "stage_record_id": str(stage_record_id), **body},
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assignment = uow.repo(AssignmentRepository).get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.record_stage_result",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            attempt_repo = uow.repo(AttemptRepository)
            attempt = attempt_repo.get(assignment.attempt_id)
            prior_sealed = _extract_sealed_outputs(attempt)
            stage = attempt_repo.get_stage(stage_record_id)
            if (
                stage.attempt_id != assignment.attempt_id
                or stage.run_id != assignment.run_id
                or stage.task_id != assignment.task_id
                or stage.fencing_token != parsed_claim.fencing_token
            ):
                raise Conflict(
                    ErrorCode.LEASE_LOST,
                    "stage_record_id does not belong to the fenced assignment",
                    details={"stage_record_id": str(stage_record_id)},
                )
            task = uow.repo(RunTaskRepository).get(assignment.task_id)
            run = uow.repo(RunRepository).get(assignment.run_id)
            stage_payload, resolved_output_digest, blockers = _validate_stage_proof(
                uow,
                stage=stage,
                state=stage_state,
                task=task,
                attempt=attempt,
                payload=result_payload,
                output_digest=output_digest,
                output_id=raw_output_id,
            )
            updated = record_stage_result(
                uow,
                assignment_id=assignment_id,
                fencing_token=parsed_claim.fencing_token,
                stage_id=str(body.get("stage_id", stage.stage_id)),
                stage_execution_id=stage_record_id,
                state=stage_state,
                result_payload=stage_payload,
                output_digest=resolved_output_digest,
                error_code=error_code,
                outcome_kind=outcome_kind,
                complete_assignment=bool(body.get("complete_assignment", False)),
                now=now,
                ids=app.ids,
            )
            if (
                blockers is not None
                and stage_payload is not None
                and updated.outcome_kind in {"verdict_green", "verdict_red", "verdict_attention"}
            ):
                record_review_verdict(
                    uow,
                    run_id=run.id,
                    task_id=task.id,
                    profile=task.review_profile or task.profile,
                    verdict=ReviewVerdict(stage_payload["verdict"]),
                    tree_digest=str(resolved_output_digest),
                    open_blockers=blockers,
                    summary=str(stage_payload.get("residual_risk") or stage_payload["verdict"]),
                    ids=app.ids,
                    now=now,
                )
            if prior_sealed:
                _preserve_sealed_outputs(attempt_repo, assignment.attempt_id, prior_sealed)
            decision, decision_record, advanced_task = advance_task(
                uow,
                run_id=assignment.run_id,
                task_id=assignment.task_id,
                ids=app.ids,
                now=now,
            )
            complete_run_if_terminal(
                uow,
                run_id=assignment.run_id,
                actor_id=basis.actor.principal_id,
                ids=app.ids,
                now=now,
            )
            bundle = uow.repo(ExecutionBundleRepository).get(assignment.run_id)
            next_instruction = _decision_to_instruction(decision, bundle.workflow_definition, advanced_task)
            result: JsonObject = {
                "task_status": advanced_task.status.value,
                "next": next_instruction,
                "stage_record_id": str(updated.id),
                "state": updated.state.value,
                "outcome_kind": updated.outcome_kind,
                "fencing_token": updated.fencing_token,
                "decision_id": str(decision_record.id),
            }
            _idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.record_stage_result",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            if decision.action in {"accept", "done", "fail", "rework", "new_attempt"}:
                get_attempt_live_broker(app).mark_ended(assignment.attempt_id)
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


async def _release_assignment(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed_claim = _extract_claim(body, assignment_id)
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.release_assignment", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed_claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.release_assignment",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            task_repo = uow.repo(RunTaskRepository)
            task = task_repo.get(assignment.task_id)

            # Idempotent ack when advance_task already completed the assignment cleanly on this epoch.
            if (
                assignment.state is AssignmentState.COMPLETED
                and assignment.fencing_token == parsed_claim.fencing_token
                and task.fencing_epoch == parsed_claim.fencing_token
            ):
                result: JsonObject = {
                    "assignment_id": str(assignment.id),
                    "state": assignment.state.value,
                    "task_status": task.status.value,
                    "fencing_epoch": task.fencing_epoch,
                }
                _idempotency_store(
                    uow,
                    workspace_id=assignment.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.release_assignment",
                    req_digest=req_digest,
                    result=result,
                    now=now,
                )
                uow.commit()
                return dict(result), False

            lease = assign_repo.get_lease(assignment_id)
            if (
                assignment.state is not AssignmentState.ACTIVE
                or assignment.fencing_token != parsed_claim.fencing_token
                or task.fencing_epoch != parsed_claim.fencing_token
                or now >= lease.expires_at
                or task.current_attempt_id != assignment.attempt_id
            ):
                raise Conflict(ErrorCode.LEASE_LOST, "Stale fencing_token or inactive assignment")

            attempt_repo = uow.repo(AttemptRepository)
            attempt_stages = attempt_repo.list_stages(assignment.attempt_id)
            if any(stage.state is StageState.RUNNING for stage in attempt_stages):
                raise PreconditionFailed(
                    ErrorCode.INVALID_TRANSITION,
                    "Cannot release assignment while a stage is actively running",
                    details={"assignment_id": str(assignment_id)},
                )

            released = replace(
                assignment,
                state=AssignmentState.RELEASED,
                finished_at=now,
                row_version=assignment.row_version + 1,
            )
            assign_repo.save(released, expected_version=assignment.row_version)
            revoke_assignment_tokens(uow, assignment_id=assignment.id, by=basis.actor.principal_id, now=now)

            recovered, _ = recover_interrupted_task(uow, assignment, now=now, stopped=AttemptState.CANCELLED)
            next_task_status = recovered.status
            next_epoch = recovered.fencing_epoch

            result = {
                "assignment_id": str(released.id),
                "state": released.state.value,
                "task_status": next_task_status.value,
                "fencing_epoch": next_epoch,
            }
            _idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.release_assignment",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


def _publish_staged_prompt(
    app: App,
    uow: UnitOfWork,
    *,
    basis: AuthBasis,
    meta: RequestMeta,
    manifest: StoredContextManifest,
    prompt_blob: Mapping[str, Any],
    rendered_prompt_digest: str,
    now: datetime,
) -> tuple[FileVersionId, str]:
    staged = artifacts.consume_staged_blob(
        uow,
        ref=dict(prompt_blob),
        workspace_id=manifest.workspace_id,
        request_id=meta.request_id,
        now=now,
    )
    if staged.digest.value != rendered_prompt_digest:
        raise ValidationFailed(
            ErrorCode.BLOB_DIGEST_MISMATCH,
            "staged prompt digest differs from rendered_prompt_digest",
            details={
                "reason": "digest",
                "expected": rendered_prompt_digest,
                "actual": staged.digest.value,
            },
        )
    effective_cfg = app.config.effective(
        uow.repo(ConfigStore),
        uow.repo(ScopeTree),
        ScopeRef(ScopeKind.PROJECT, ScopeId(manifest.project_id)),
    )
    safety = artifacts.scan_staged_blob(
        app.gateways,
        staged,
        "prompt.md",
        artifacts.build_safety_rules(effective_cfg),
        declared_media_type=staged.media_type,
        origin=artifacts.FileOrigin.EVIDENCE,
    )
    default_cls = artifacts.Classification(str(effective_cfg.get("artifacts.default_classification")))
    classification = default_cls if safety.verdict() == "ok" else artifacts.Classification.RESTRICTED
    registered = artifacts.register_file_version(
        uow,
        workspace_id=manifest.workspace_id,
        project_id=manifest.project_id,
        title=f"Prompt for {manifest.id}",
        origin=artifacts.FileOrigin.EVIDENCE,
        staged=staged,
        original_filename="prompt.md",
        media_type=staged.media_type,
        source=artifacts.VersionSource("generated", f"context:{manifest.id}", now),
        classification=classification,
        safety=safety,
        created_by=basis.actor.principal_id,
        ids=app.ids,
        now=now,
    )
    return FileVersionId(UUID(str(registered["file_version_id"]))), staged.digest.value


def _authorize_finalize_manifest(
    app: App,
    uow: UnitOfWork,
    *,
    basis: AuthBasis,
    body: Mapping[str, Any],
    manifest_id: ContextManifestId,
    now: datetime,
) -> tuple[StoredContextManifest, _ParsedClaim | None, UUID | None]:
    existing = get_context_manifest(uow, manifest_id)
    raw_claim = body.get("claim")
    if isinstance(raw_claim, Mapping):
        claim_map = cast("Mapping[str, Any]", raw_claim)
        claim_assign_id = _uuid(claim_map.get("assignment_id"), "claim.assignment_id")
        parsed_claim = _extract_claim(body, claim_assign_id)
        assign_repo = uow.repo(AssignmentRepository)
        assignment = assign_repo.get(claim_assign_id)
        _check_worker_uow_access(
            app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
        )
        _check_claim_binding(parsed_claim, assignment)
        lease = assign_repo.get_lease(claim_assign_id)
        if assignment.state is not AssignmentState.ACTIVE or lease.expires_at <= now:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "cannot finalize context for inactive or expired assignment",
                details={"assignment_id": str(claim_assign_id)},
            )
        if existing.workspace_id != assignment.workspace_id or existing.attempt_id != assignment.attempt_id:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "context manifest does not belong to the fenced assignment",
                details={"assignment_id": str(claim_assign_id), "manifest_id": str(manifest_id)},
            )
    else:
        claim_assign_id = None
        parsed_claim = None
        grant = basis.actor.grant
        assert grant is not None  # noqa: S101
        assert grant.worker_id is not None  # noqa: S101
        _check_worker_uow_access(
            app, uow, basis, workspace_id=existing.workspace_id, worker_id=grant.worker_id
        )

    if existing.state is ManifestState.FINAL:
        raise PreconditionFailed(
            ErrorCode.CONTEXT_CONFLICT,
            "context manifest is already finalized",
            details={"manifest_id": str(existing.id)},
        )
    return existing, parsed_claim, claim_assign_id


def _build_finalize_submission(
    app: App,
    uow: UnitOfWork,
    *,
    basis: AuthBasis,
    meta: RequestMeta,
    existing: StoredContextManifest,
    body: Mapping[str, Any],
    manifest_id: ContextManifestId,
    now: datetime,
) -> PhaseBSubmission:
    raw_host_rows = body["host_meta"] if "host_meta" in body else body.get("host_blocks", [])
    if not isinstance(raw_host_rows, list):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "host_meta / host_blocks must be an array")
    host_meta = (
        tuple(cast("list[dict[str, Any]]", raw_host_rows))
        if "host_meta" in body
        else _strip_host_block_text(cast("list[dict[str, Any]]", raw_host_rows))
    )
    raw_facts = body["facts_meta"] if "facts_meta" in body else body.get("host_facts", {})
    raw_selection = body["claimed_selection"] if "claimed_selection" in body else body.get("selection", {})
    if not isinstance(raw_facts, Mapping) or not isinstance(raw_selection, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "facts_meta/host_facts and claimed_selection/selection must be objects",
        )
    prompt_blob = body.get("prompt_staged_blob")
    raw_pfv = body.get("prompt_file_version_id")
    if prompt_blob is not None and not isinstance(prompt_blob, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "prompt_staged_blob must be an object",
            details={"field": "prompt_staged_blob"},
        )
    if (prompt_blob is None) == (raw_pfv is None):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Exactly one of prompt_staged_blob or prompt_file_version_id is required",
            details={"field": "prompt_staged_blob"},
        )
    rendered_prompt_digest = str(body.get("rendered_prompt_digest", ""))
    draft_digest = str(body.get("draft_digest", ""))
    estimator_id = str(body.get("estimator_id", ""))
    expected_fin = body.get("expected_finalization_digest")
    expected_finalization_digest = (
        expected_fin
        if isinstance(expected_fin, str) and expected_fin
        else _compute_finalization_digest_from_request(
            manifest_id=str(manifest_id),
            estimator_id=estimator_id,
            draft_digest=draft_digest,
            host_meta=host_meta,
            selection=cast("Mapping[str, Any]", raw_selection),
            rendered_prompt_digest=rendered_prompt_digest,
        )
    )
    if isinstance(prompt_blob, Mapping):
        prompt_file_version_id, published_digest = _publish_staged_prompt(
            app,
            uow,
            basis=basis,
            meta=meta,
            manifest=existing,
            prompt_blob=cast("Mapping[str, Any]", prompt_blob),
            rendered_prompt_digest=rendered_prompt_digest,
            now=now,
        )
        artifact_prompt_digest = str(body.get("artifact_prompt_digest") or published_digest)
    else:
        prompt_file_version_id = FileVersionId(_uuid(raw_pfv, "prompt_file_version_id"))
        artifact_prompt_digest = str(body.get("artifact_prompt_digest") or rendered_prompt_digest)

    return PhaseBSubmission(
        manifest_id=manifest_id,
        draft_digest=draft_digest,
        estimator_id=estimator_id,
        host_meta=host_meta,
        facts_meta=dict(cast("Mapping[str, Any]", raw_facts)),
        claimed_selection=dict(cast("Mapping[str, Any]", raw_selection)),
        rendered_prompt_digest=rendered_prompt_digest,
        artifact_prompt_digest=artifact_prompt_digest,
        prompt_file_version_id=prompt_file_version_id,
        finalized_at=str(body.get("finalized_at", now.isoformat())),
        expected_finalization_digest=expected_finalization_digest,
        store_host_content=bool(body.get("store_host_content", False)),
        runtime_self_loaded=tuple(cast("list[dict[str, Any]]", body.get("runtime_self_loaded", []))),
    )


async def _finalize_manifest(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    meta = request_meta(request)
    if meta.idempotency_key is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Idempotency-Key is forbidden on finalize-manifest",
            details={"field": "Idempotency-Key", "reason": "not_idempotent"},
        )
    manifest_id = ContextManifestId(_uuid(request.path_params.get("manifest_id"), "manifest_id"))
    body = _json_body(await request.body())
    if "manifest_id" in body and _uuid(body.get("manifest_id"), "manifest_id") != manifest_id:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Body manifest_id does not match URL manifest_id",
            details={"field": "manifest_id"},
        )

    def _run() -> dict[str, Any]:
        now = app.clock.now()
        with app.uow_factory(meta, readonly=False) as uow:
            existing, parsed_claim, claim_assign_id = _authorize_finalize_manifest(
                app, uow, basis=basis, body=body, manifest_id=manifest_id, now=now
            )
            submission = _build_finalize_submission(
                app,
                uow,
                basis=basis,
                meta=meta,
                existing=existing,
                body=body,
                manifest_id=manifest_id,
                now=now,
            )
            if parsed_claim is not None and claim_assign_id is not None:
                stored, verified = finalize_stage_context(
                    uow,
                    assignment_id=claim_assign_id,
                    fencing_token=parsed_claim.fencing_token,
                    submission=submission,
                    now=now,
                )
            else:
                stored, verified = finalize_context_manifest(uow, submission=submission, now=now)
            uow.commit()
            doc = stored.manifest_document
            return {
                "manifest_id": str(stored.id),
                "state": stored.state.value,
                "mode": str(doc.get("mode") or "budgeted"),
                "task_digest": str(doc.get("task_digest") or ""),
                "prompt_digest": str(
                    stored.prompt_digest or doc.get("prompt_digest") or submission.rendered_prompt_digest
                ),
                "total_tokens_estimate": int(doc.get("total_tokens_estimate") or 0),
                "finalization_digest": verified.finalization_digest,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


@dataclass(frozen=True, slots=True)
class _ParsedFailureRequest:
    claim: _ParsedClaim
    stage_record_id: UUID | None
    error_class: str
    detail: str
    worktree_dirty: bool
    retry_after_seconds: int | None
    usage: object


def _parse_failure_request(body: Mapping[str, Any], assignment_id: UUID) -> _ParsedFailureRequest:
    parsed_claim = _extract_claim(body, assignment_id)
    raw_stage_id = body.get("stage_record_id")
    stage_record_id = _uuid(raw_stage_id, "stage_record_id") if raw_stage_id is not None else None
    raw_error_class = body.get("error_class")
    if not isinstance(raw_error_class, str) or not raw_error_class.strip():
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "error_class must be a non-empty string",
            details={"field": "error_class"},
        )
    raw_detail = body.get("detail")
    if not isinstance(raw_detail, str):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "detail must be a string",
            details={"field": "detail"},
        )
    worktree_dirty = body.get("worktree_dirty")
    if not isinstance(worktree_dirty, bool):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "worktree_dirty must be a boolean",
            details={"field": "worktree_dirty"},
        )
    raw_retry_after = body.get("retry_after_seconds")
    retry_after = (
        _int_field(raw_retry_after, "retry_after_seconds", minimum=0) if raw_retry_after is not None else None
    )
    return _ParsedFailureRequest(
        claim=parsed_claim,
        stage_record_id=stage_record_id,
        error_class=raw_error_class.strip(),
        detail=raw_detail,
        worktree_dirty=worktree_dirty,
        retry_after_seconds=retry_after,
        usage=body.get("usage"),
    )


def _close_running_stages_on_failure(
    attempt_repo: AttemptRepository,
    *,
    assignment: Assignment,
    parsed: _ParsedFailureRequest,
    now: datetime,
) -> None:
    is_shutdown = parsed.error_class == "worker_shutdown"
    terminal_stage_state = StageState.CANCELLED if is_shutdown else StageState.FAILED
    terminal_outcome_kind = "cancelled" if is_shutdown else "runtime_error"
    stage_error_code = parsed.error_class.upper()
    failure_payload: dict[str, Any] = {
        "error_class": parsed.error_class,
        "detail": parsed.detail,
        "worktree_dirty": parsed.worktree_dirty,
    }
    if parsed.retry_after_seconds is not None:
        failure_payload["retry_after_seconds"] = parsed.retry_after_seconds
    if parsed.usage is not None:
        failure_payload["usage"] = parsed.usage

    if parsed.stage_record_id is not None:
        target_stage = attempt_repo.get_stage(parsed.stage_record_id)
        if (
            target_stage.attempt_id != assignment.attempt_id
            or target_stage.fencing_token != parsed.claim.fencing_token
        ):
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "stage_record_id does not belong to the fenced assignment",
                details={"stage_record_id": str(parsed.stage_record_id)},
            )
        if target_stage.state is StageState.RUNNING:
            attempt_repo.save_stage(
                replace(
                    target_stage,
                    state=terminal_stage_state,
                    finished_at=now,
                    result_payload=failure_payload,
                    error_code=stage_error_code,
                    outcome_kind=terminal_outcome_kind,
                )
            )

    for running_stage in attempt_repo.list_stages(assignment.attempt_id):
        if running_stage.state is StageState.RUNNING:
            attempt_repo.save_stage(
                replace(
                    running_stage,
                    state=terminal_stage_state,
                    finished_at=now,
                    result_payload=failure_payload,
                    error_code=stage_error_code,
                    outcome_kind=terminal_outcome_kind,
                )
            )


async def _report_attempt_failure(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = _uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = _json_body(await request.body())
    parsed = _parse_failure_request(body, assignment_id)
    meta = request_meta(request)

    def _run() -> tuple[dict[str, Any], bool]:
        now = app.clock.now()
        req_digest = _worker_request_digest(
            "execution.report_attempt_failure", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            _check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            _check_claim_binding(parsed.claim, assignment)

            replayed = _idempotency_lookup(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.report_attempt_failure",
                req_digest=req_digest,
            )
            if replayed is not None:
                return dict(replayed), True

            task_repo = uow.repo(RunTaskRepository)
            task = task_repo.get(assignment.task_id)
            lease = assign_repo.get_lease(assignment_id)
            if (
                assignment.state is not AssignmentState.ACTIVE
                or assignment.fencing_token != parsed.claim.fencing_token
                or task.fencing_epoch != parsed.claim.fencing_token
                or now >= lease.expires_at
                or task.current_attempt_id != assignment.attempt_id
            ):
                raise Conflict(ErrorCode.LEASE_LOST, "Stale fencing_token or inactive assignment")

            attempt_repo = uow.repo(AttemptRepository)
            _close_running_stages_on_failure(attempt_repo, assignment=assignment, parsed=parsed, now=now)

            released = replace(
                assignment,
                state=AssignmentState.RELEASED,
                finished_at=now,
                row_version=assignment.row_version + 1,
            )
            assign_repo.save(released, expected_version=assignment.row_version)
            revoke_assignment_tokens(uow, assignment_id=assignment.id, by=basis.actor.principal_id, now=now)

            recovered, next_attempt_state = recover_interrupted_task(
                uow,
                assignment,
                now=now,
                dirty=parsed.worktree_dirty,
                stopped=AttemptState.CANCELLED
                if parsed.error_class == "worker_shutdown"
                else AttemptState.FAILED,
            )
            next_task_status = recovered.status
            next_epoch = recovered.fencing_epoch

            result: JsonObject = {
                "recorded": True,
                "assignment_id": str(released.id),
                "attempt_id": str(assignment.attempt_id),
                "state": released.state.value,
                "attempt_state": next_attempt_state.value,
                "task_status": next_task_status.value,
                "fencing_epoch": next_epoch,
                "error_class": parsed.error_class,
                "worktree_dirty": parsed.worktree_dirty,
            }
            _idempotency_store(
                uow,
                workspace_id=assignment.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.report_attempt_failure",
                req_digest=req_digest,
                result=result,
                now=now,
            )
            uow.commit()
            return dict(result), False

    payload, replayed = await run_in_threadpool(_run)
    headers = {"Idempotency-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=200, headers=headers)


def build_worker_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct worker claim/heartbeat/stage/output/release/failure/finalization routes."""

    async def hb(req: Request) -> Response:
        return await _worker_heartbeat(app, req)

    async def claim(req: Request) -> Response:
        return await _claim_assignment(app, req)

    async def assign_hb(req: Request) -> Response:
        return await _assignment_heartbeat(app, req)

    async def start(req: Request) -> Response:
        return await _start_stage(app, req)

    async def seal_output(req: Request) -> Response:
        return await _seal_output(app, req)

    async def result(req: Request) -> Response:
        return await _stage_result(app, req)

    async def release(req: Request) -> Response:
        return await _release_assignment(app, req)

    async def failure(req: Request) -> Response:
        return await _report_attempt_failure(app, req)

    async def finalize(req: Request) -> Response:
        return await _finalize_manifest(app, req)

    return (
        AsgiRoute("/api/v1/worker/heartbeat", hb, methods=("POST",), name="worker_heartbeat"),
        AsgiRoute(
            "/api/v1/worker/assignments/claim", claim, methods=("POST",), name="worker_claim_assignment"
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/heartbeat",
            assign_hb,
            methods=("POST",),
            name="worker_assignment_heartbeat",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/stages",
            start,
            methods=("POST",),
            name="worker_begin_stage",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/outputs",
            seal_output,
            methods=("POST",),
            name="worker_seal_output",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
            result,
            methods=("POST",),
            name="worker_record_stage_result",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/release",
            release,
            methods=("POST",),
            name="worker_release_assignment",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/failure",
            failure,
            methods=("POST",),
            name="worker_report_attempt_failure",
        ),
        AsgiRoute(
            "/api/v1/context-manifests/{manifest_id}/finalize",
            finalize,
            methods=("POST",),
            name="worker_finalize_context_manifest",
        ),
    )
