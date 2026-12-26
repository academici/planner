"""Shared worker protocol helpers: claims, idempotency, digests, and workflow projection."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from ai_core.canonical import CanonicalError  # pyright: ignore[reportMissingTypeStubs]

from planner.application_bus.context import AuthBasis
from planner.application_bus.ports import IdempotencyReceipt, IdempotencyStore
from planner.bootstrap.composition import App
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, ValidationFailed
from planner.kernel.ids import (
    ScopeId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import RequestMeta, UnitOfWork
from planner.modules.access.public import (
    RbacAuthorizer,
    TokenSecret,
    effective_permissions,
    worker_credential_current,
)
from planner.modules.access.public import parse_runtime_token_secret as _access_parse_runtime_token_secret
from planner.modules.context.public import (
    canonical_json_digest,
)
from planner.modules.execution.public import (
    AdvanceDecision,
    Assignment,
    DecisionRecord,
    RunTask,
    StageState,
)

IDEMPOTENCY_TTL = timedelta(hours=24)
MAX_LEASE_TTL_SECONDS = 3600
AGENT_STAGE_TYPES = frozenset({"agent_step", "agent_review", "advisor_consult"})
DEFAULT_CONTEXT_TOTAL_LIMIT = 50_000
DEFAULT_HOST_MAX_BYTES = 262_144
DEFAULT_HOST_MAX_WORK_PATHS = 64
DEFAULT_ASSIGNMENT_PERMISSIONS = frozenset(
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
B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
LOWER_HEX_RE = re.compile(r"^[0-9a-f]+$")
VALID_GIT_MODES = frozenset({"100644", "100755", "120000"})


OUTCOME_KIND_TO_STAGE_STATE: Mapping[str, StageState] = {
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

V1_HOST_STATUS: Mapping[str, str] = {
    "included": "ok",
    "ok": "ok",
    "missing": "missing",
    "unreadable": "unreadable",
    "too_large": "too_large",
    "denied": "denied",
    "skipped_duplicate": "skipped_duplicate",
}


@dataclass(frozen=True, slots=True)
class ParsedClaim:
    fencing_token: int
    attempt_id: UUID | None = None
    worker_id: UUID | None = None


def parse_uuid(value: object, field: str) -> UUID:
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


def int_field(value: object, field: str, *, minimum: int = 1, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{field} must be an integer >= {minimum}",
            details={"field": field},
        )
    if maximum is not None and value > maximum:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{field} must be an integer <= {maximum}",
            details={"field": field, "maximum": maximum},
        )
    return value


def resolve_max_lease_ttl(settings: Mapping[str, Any] | None) -> int:
    """Return the effective lease TTL ceiling, capped downward by config if set."""
    if isinstance(settings, Mapping):
        raw = settings.get("execution.lease.max_ttl_seconds")
        if type(raw) is int and 1 <= raw < MAX_LEASE_TTL_SECONDS:
            return raw
    return MAX_LEASE_TTL_SECONDS


def extract_claim(body: Mapping[str, Any], assignment_id: UUID) -> ParsedClaim:
    raw_claim = body.get("claim")
    if isinstance(raw_claim, Mapping):
        claim = cast("Mapping[str, Any]", raw_claim)
        claim_assign = parse_uuid(claim.get("assignment_id"), "claim.assignment_id")
        if claim_assign != assignment_id:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "claim.assignment_id does not match URL assignment_id",
                details={"field": "claim.assignment_id"},
            )
        attempt_id = parse_uuid(claim.get("attempt_id"), "claim.attempt_id")
        worker_id = parse_uuid(claim.get("worker_id"), "claim.worker_id")
        fencing = int_field(claim.get("fencing_token"), "claim.fencing_token")
        return ParsedClaim(fencing_token=fencing, attempt_id=attempt_id, worker_id=worker_id)
    if raw_claim is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "claim must be a JSON object",
            details={"field": "claim"},
        )
    fencing = int_field(body.get("fencing_token"), "fencing_token")
    return ParsedClaim(fencing_token=fencing)


def check_claim_binding(parsed: ParsedClaim, assignment: Assignment) -> None:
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


def check_worker_uow_access(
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


def worker_request_digest(operation: str, payload: Mapping[str, Any]) -> str:
    try:
        return canonical_json_digest({"operation": operation, "dto": dict(payload)})
    except CanonicalError as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, str(exc)) from None


def idempotency_lookup(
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


def idempotency_store(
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
            expires_at=now + IDEMPOTENCY_TTL,
        )
    )


def find_workflow_stage(workflow: Mapping[str, Any], stage_id: str) -> Mapping[str, Any] | None:
    raw_stages = workflow.get("stages", ())
    if not isinstance(raw_stages, Sequence):
        return None
    for item in cast("Sequence[object]", raw_stages):
        if isinstance(item, Mapping):
            stage_map = cast("Mapping[str, Any]", item)
            if stage_map.get("id") == stage_id:
                return stage_map
    return None


def decision_to_instruction(
    decision: AdvanceDecision | DecisionRecord,
    workflow: Mapping[str, Any],
    task: RunTask,
) -> dict[str, Any]:
    if decision.action == "run_stage" and decision.stage_id is not None:
        stage_def = find_workflow_stage(workflow, decision.stage_id) or {}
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


def task_wire_summary(task: RunTask) -> dict[str, Any]:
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


def parse_runtime_token_secret(raw: object) -> TokenSecret:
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
        return _access_parse_runtime_token_secret(raw)
    except ValidationFailed:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "invalid runtime_token_secret",
            details={"field": "runtime_token_secret"},
        ) from None


def positive_config_int(config: Mapping[str, Any], key: str, *, default: int) -> int:
    raw = config.get(key)
    if type(raw) is int and raw >= 1:
        return raw
    return default


def resolve_agent_role(stage_type: str, stage_def: Mapping[str, Any] | None) -> str:
    if stage_def is not None:
        raw_role = stage_def.get("role")
        if isinstance(raw_role, str) and raw_role.strip():
            return raw_role.strip()
    if stage_type == "agent_review":
        return "reviewer"
    if stage_type == "advisor_consult":
        return "advisor"
    return "executor"
