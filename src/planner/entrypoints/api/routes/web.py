"""Additional HTTP routes required by the planner web frontend and Playwright E2E suite."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid5

from planner.application_bus.client import EmbeddedClient, QueryMeta
from planner.application_bus.context import AuthBasis
from planner.application_bus.ports import EventReader, IdempotencyReceipt, IdempotencyStore
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    JSONResponse,
    Request,
    Response,
    StreamingResponse,
    run_in_threadpool,
)
from planner.entrypoints.api.auth import (
    SESSION_COOKIE_NAME,
    authenticate_session_cookie,
    request_auth_basis,
)
from planner.entrypoints.api.etag import check_version, encode_etag, parse_if_match, parse_if_none_match
from planner.entrypoints.api.live_attempts import get_attempt_live_broker
from planner.entrypoints.api.middleware import BodyPolicy
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    PlannerError,
    PreconditionFailed,
    Unauthenticated,
    ValidationFailed,
    error_for,
)
from planner.kernel.ids import (
    AttemptId,
    EntityId,
    FileVersionId,
    PlanId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkspaceId,
)
from planner.kernel.ports_uow import Isolation, RequestMeta, Surface, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef, ScopeRegistry
from planner.modules.access.domain.roles import ROLE_RANK, Role
from planner.modules.access.generated.commands import DisablePrincipal, RevokeMembership, RotateToken
from planner.modules.access.generated.queries import ListMemberships, ListTokens, WhoAmI
from planner.modules.access.ports import MembershipRepository
from planner.modules.access.public import RbacAuthorizer, effective_permissions, resolve_local_owner
from planner.modules.artifacts.generated.commands import (
    AddFile,
    AddFileVersion,
    RestoreFile,
    TrashFile,
)
from planner.modules.artifacts.generated.queries import (
    GetFile,
    GetFileVersion,
    ListFiles,
    ListFileVersions,
)
from planner.modules.execution.application.dispatch import stale_check_ids_for_task
from planner.modules.execution.public import (
    TERMINAL_TASK_STATUSES,
    AssignmentRepository,
    AttemptRepository,
    AttemptStage,
    AttemptState,
    BudgetRepository,
    CheckExecution,
    CheckExecutionRepository,
    DecisionRecord,
    DecisionRecordRepository,
    DecisionRequest,
    ExecutionBundleRepository,
    InboxRepository,
    ReviewRepository,
    Run,
    RunRepository,
    RunStatus,
    RunTask,
    RunTaskRepository,
    StageState,
    TaskStatus,
    advance_task,
    answer_decision_request,
    cancel_run,
    canonical_digest,
    complete_run_if_terminal,
    pause_run,
    resume_run,
    schedule_ready_tasks,
    start_planned_run,
)
from planner.modules.extensions.public import (
    ResourceKind,
    ResourceVersionView,
    builtin_resource_view,
    builtin_resources_root,
    load_builtin_resources,
)
from planner.modules.planning.domain.calibration import calibration_findings, resolve_calibration, review_caps
from planner.modules.planning.domain.check_spec import CheckKind, CheckSpec, ManualDefinition
from planner.modules.planning.domain.compile_graph import compile_execution_graph
from planner.modules.planning.domain.execution_spec_compiler import (
    CompletionConditionSpec,
    ExecutionSpec,
    compile_revision_to_execution_spec,
    validate_execution_spec,
)
from planner.modules.planning.domain.phase import DesignState
from planner.modules.planning.domain.review_requirement import RequiredReview
from planner.modules.planning.domain.specification import from_document
from planner.modules.planning.generated.commands import (
    AbandonDraft,
    CreatePlan,
    PublishRevision,
    RebaseDraft,
    RestoreRevision,
    SaveDraft,
)
from planner.modules.planning.generated.documents import specification_doc_from_json
from planner.modules.planning.generated.queries import (
    DiffRevisions,
    ExportSpecification,
    GetEntity,
    GetRevision,
    ListDrafts,
    ListEntities,
    ListPlans,
    ListRevisions,
    PlanStats,
    PreviewPublication,
    ReadText,
    ReadyPreview,
    ResolvePlanRef,
    Simulate,
    ValidateDraft,
)
from planner.modules.planning.ports import PlanRepository, RevisionRepository
from planner.modules.planning.public import get_revision_specification, validate_published_revision
from planner.modules.settings.generated.commands import (
    ImportConfig,
    LockValue,
    LockValueScope,
    RemoveValue,
    SetValue,
    UnlockValue,
    UnlockValueScope,
    UnsetValue,
)
from planner.modules.settings.generated.queries import (
    ExplainConfig,
    ExportConfig,
    GetHistory,
    GetSchema,
    ListEntries,
)
from planner.modules.workspace.generated.commands import CreateProject, RegisterWorker, SetWorkerState
from planner.modules.workspace.generated.queries import (
    GetHost,
    GetProject,
    ListHosts,
    ListProjectRepositories,
    ListProjects,
    ListRepositories,
    ListWorkers,
)
from planner.modules.workspace.ports import ProjectRepository
from planner.platform.config.store import ConfigStore, ScopeTree

__all__ = ["WEB_BODY_POLICIES", "build_web_routes"]

_MANUAL_CHECK_NS = UUID("8df76f2a-b5be-49f1-8b4d-e38b5d0f9f1a")
_TERMINAL_RUN_STATUS_WIRE: Mapping[RunStatus, str] = {
    RunStatus.COMPLETED: "succeeded",
}
_ATTEMPT_LIVE_RECHECK_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class _ExecutionInputs:
    mode: Literal["full", "progressive_per_phase"]
    overrides: dict[str, Any]
    task_keys: tuple[str, ...]
    phases: tuple[str, ...]
    stop_after: str | None

    def normalized_selection(self) -> dict[str, Any] | None:
        sel: dict[str, Any] = {}
        if self.task_keys:
            sel["task_keys"] = list(self.task_keys)
        if self.phases:
            sel["phases"] = list(self.phases)
        if self.stop_after is not None:
            sel["stop_after"] = self.stop_after
        return sel or None

    def digest_payload(
        self,
        *,
        plan_id: PlanId,
        revision_id: RevisionId,
        revision_digest: str,
    ) -> dict[str, Any]:
        return {
            "plan_id": str(plan_id),
            "revision_id": str(revision_id),
            "revision_digest": revision_digest,
            "mode": self.mode,
            "overrides": self.overrides,
            "selection": self.normalized_selection(),
        }


_READINESS_OPERATION = "execution.revision_readiness"
_READINESS_TTL = timedelta(minutes=30)


def _parse_string_list(raw: object, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, Mapping)):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"{field} must be a list of non-empty strings", details={"field": field}
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in cast("Sequence[object]", raw):
        if not isinstance(item, str) or not item.strip():
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"{field} entries must be non-empty strings",
                details={"field": field},
            )
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _parse_scope_phases(raw_scope: object) -> tuple[str, ...]:
    if raw_scope is None:
        return ()
    if not isinstance(raw_scope, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "scope must be a JSON object", details={"field": "scope"}
        )
    scope_map = cast("Mapping[str, Any]", raw_scope)
    scope_kind = scope_map.get("kind")
    if scope_kind not in {"plan", "phases"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid scope.kind {scope_kind!r}",
            details={"field": "scope.kind"},
        )
    if scope_kind != "phases":
        return ()
    phases = _parse_string_list(scope_map.get("phase_keys"), "scope.phase_keys")
    if not phases:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "scope.phase_keys is required when scope.kind is 'phases'",
            details={"field": "scope.phase_keys"},
        )
    return phases


def _parse_selection_fields(
    raw_selection: object,
) -> tuple[tuple[str, ...], tuple[str, ...], str | None]:
    if raw_selection is None:
        return (), (), None
    if not isinstance(raw_selection, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "selection must be a JSON object", details={"field": "selection"}
        )
    sel_map = cast("Mapping[str, Any]", raw_selection)
    unknown_fields = set(sel_map) - {"task_keys", "phases", "stop_after"}
    if unknown_fields:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported selection fields: {', '.join(sorted(unknown_fields))}",
            details={"field": "selection"},
        )
    task_keys = _parse_string_list(sel_map.get("task_keys"), "selection.task_keys")
    sel_phases = _parse_string_list(sel_map.get("phases"), "selection.phases")
    raw_stop = sel_map.get("stop_after")
    stop_after: str | None = None
    if raw_stop is not None:
        if not isinstance(raw_stop, str) or not raw_stop.strip():
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "selection.stop_after must be a non-empty string",
                details={"field": "selection.stop_after"},
            )
        stop_after = raw_stop.strip()
    return task_keys, sel_phases, stop_after


def _parse_execution_inputs(body: Mapping[str, Any]) -> _ExecutionInputs:
    raw_mode = body.get("mode")
    if raw_mode is None:
        mode: Literal["full", "progressive_per_phase"] = "full"
    elif raw_mode in {"full", "progressive_per_phase"}:
        mode = cast("Literal['full', 'progressive_per_phase']", raw_mode)
    else:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid execution mode {raw_mode!r}",
            details={"field": "mode"},
        )

    raw_overrides = body.get("overrides")
    if raw_overrides is None:
        overrides: dict[str, Any] = {}
    elif isinstance(raw_overrides, Mapping):
        overrides = dict(cast("Mapping[str, Any]", raw_overrides))
    else:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "overrides must be a JSON object", details={"field": "overrides"}
        )

    scope_phases = _parse_scope_phases(body.get("scope"))
    task_keys, sel_phases, stop_after = _parse_selection_fields(body.get("selection"))
    phases = tuple(dict.fromkeys((*scope_phases, *sel_phases)))

    return _ExecutionInputs(
        mode=mode,
        overrides=overrides,
        task_keys=task_keys,
        phases=phases,
        stop_after=stop_after,
    )


def _validate_selection_targets(
    tasks_by_key: Mapping[str, Any],
    valid_phases: frozenset[str],
    inputs: _ExecutionInputs,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = [
        {
            "code": "unknown_task_key",
            "severity": "error",
            "message": f"Selected task key {tk!r} does not exist in revision",
            "entity_key": tk,
            "entity_id": None,
            "pointer": None,
            "details": {"task_key": tk},
        }
        for tk in inputs.task_keys
        if tk not in tasks_by_key
    ]
    findings.extend(
        {
            "code": "unknown_phase_key",
            "severity": "error",
            "message": f"Selected phase {pk!r} does not exist in revision",
            "entity_key": pk,
            "entity_id": None,
            "pointer": None,
            "details": {"phase": pk},
        }
        for pk in inputs.phases
        if pk not in valid_phases
    )
    if inputs.stop_after is not None and inputs.stop_after not in tasks_by_key:
        findings.append(
            {
                "code": "unknown_stop_after",
                "severity": "error",
                "message": f"stop_after task {inputs.stop_after!r} does not exist in revision",
                "entity_key": inputs.stop_after,
                "entity_id": None,
                "pointer": None,
                "details": {"stop_after": inputs.stop_after},
            }
        )
    return findings


def _resolve_selected_tasks(
    compiled: ExecutionSpec,
    *,
    task_phase_by_key: Mapping[str, str],
    valid_phases: frozenset[str],
    inputs: _ExecutionInputs,
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    """Validate requested task/phase selection and expand with transitive prerequisite dependencies."""
    tasks_by_key = {t.task_key: t for t in compiled.tasks}
    selection_findings = _validate_selection_targets(tasks_by_key, valid_phases, inputs)
    if selection_findings:
        return (), selection_findings

    has_filter = bool(inputs.task_keys or inputs.phases or inputs.stop_after is not None)
    if not has_filter:
        return tuple(t.task_key for t in compiled.tasks), []

    roots: list[str] = []
    if inputs.task_keys:
        roots.extend(inputs.task_keys)
        if inputs.phases:
            phase_set = set(inputs.phases)
            roots = [k for k in roots if task_phase_by_key.get(k) in phase_set]
    elif inputs.phases:
        phase_set = set(inputs.phases)
        roots.extend(t.task_key for t in compiled.tasks if task_phase_by_key.get(t.task_key) in phase_set)
    elif inputs.stop_after is not None:
        roots.append(inputs.stop_after)

    if inputs.stop_after is not None and inputs.stop_after not in roots:
        roots.append(inputs.stop_after)

    needed: set[str] = set()
    stack = list(roots)
    while stack:
        key = stack.pop()
        if key in needed or key not in tasks_by_key:
            continue
        needed.add(key)
        stack.extend(dep for dep in tasks_by_key[key].depends_on if dep not in needed)

    ordered = tuple(t.task_key for t in compiled.tasks if t.task_key in needed)
    if not ordered:
        selection_findings.append(
            {
                "code": "empty_selection",
                "severity": "error",
                "message": "Selection matched zero tasks in revision",
                "entity_key": None,
                "entity_id": None,
                "pointer": None,
                "details": {},
            }
        )
    return ordered, selection_findings


def _subset_execution_spec(compiled: ExecutionSpec, selected_keys: frozenset[str]) -> ExecutionSpec:
    """Build a valid ``ExecutionSpec`` containing only ``selected_keys`` (preserving task order)."""
    kept_tasks = tuple(t for t in compiled.tasks if t.task_key in selected_keys)
    if not kept_tasks:
        raise PreconditionFailed(
            ErrorCode.PLAN_NOT_READY,
            "Selected task subset is empty",
        )
    if len(kept_tasks) == len(compiled.tasks):
        return compiled
    root_conditions: list[CompletionConditionSpec] = [
        CompletionConditionSpec(
            condition_id="all-tasks-succeeded",
            kind="all_tasks_succeeded",
            required=True,
            description="All selected tasks succeeded",
        )
    ]
    if any(task.checks for task in kept_tasks):
        root_conditions.append(
            CompletionConditionSpec(
                condition_id="all-checks-passed",
                kind="checks_passed",
                required=True,
                description="All bound specification checks passed",
            )
        )
    if any(task.review_required for task in kept_tasks):
        root_conditions.append(
            CompletionConditionSpec(
                condition_id="all-reviews-approved",
                kind="review_approved",
                required=True,
                description="All required reviews approved",
            )
        )
    digest_basis = {
        "schema_version": compiled.schema_version,
        "spec_id": compiled.spec_id,
        "mode": compiled.mode,
        "origin": compiled.origin.to_dict(),
        "tasks": [task.to_dict() for task in kept_tasks],
        "materials": [mat.to_dict() for mat in compiled.materials],
        "limits": compiled.limits.to_dict(),
        "completion_conditions": [cond.to_dict() for cond in root_conditions],
    }
    subset = replace(
        compiled,
        tasks=kept_tasks,
        completion_conditions=tuple(root_conditions),
        spec_digest=canonical_digest(digest_basis),
    )
    validate_execution_spec(subset)
    return subset


WEB_BODY_POLICIES: tuple[BodyPolicy, ...] = (
    BodyPolicy("POST", "/api/v1/memberships", allow_empty_body=False),
    BodyPolicy("DELETE", "/api/v1/memberships/{scope_id}/{principal_id}", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/principals/{principal_id}/disable", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/tokens/{token_id}/rotate", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/workspaces/{workspace_id}/projects", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/workspaces/{workspace_id}/workers", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/workers/{worker_id}/state", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/config/import", allow_empty_body=False),
    BodyPolicy("PUT", "/api/v1/config/entries/{scope}/{key}", allow_empty_body=False),
    BodyPolicy("DELETE", "/api/v1/config/entries/{scope}/{key}", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/config/entries/{scope}/{key}/unset", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/config/entries/{scope}/{key}/lock", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/config/entries/{scope}/{key}/unlock", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/projects/{project_id}/files", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/workspaces/{workspace_id}/files", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/files/{file_id}/versions", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/files/{file_id}/trash", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/files/{file_id}/restore", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/projects/{project_id}/plans", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/changes", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/validate", allow_empty_body=True),
    BodyPolicy(
        "POST",
        "/api/v1/plans/{plan_id}/drafts/{draft_id}/publication-preview",
        allow_empty_body=True,
    ),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/publish", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/abandon", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/rebase", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/restore", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/revisions/{revision_id}/readiness", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/runs", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/pause", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/resume", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/cancel", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/decision-requests/{request_id}/answer", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/check-executions/{check_execution_id}/verdict", allow_empty_body=False),
)


def _uuid(raw: object, field: str) -> UUID:
    if not isinstance(raw, str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID", details={"field": field})
    try:
        return UUID(raw.strip())
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID", details={"field": field}
        ) from None


def _opt_uuid(raw: str | None, field: str) -> UUID | None:
    if raw is None or not raw.strip():
        return None
    return _uuid(raw, field)


def _opt_int(raw: str | None, field: str, *, minimum: int | None = None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw)
    except ValueError:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid {field}", details={"field": field}
        ) from None
    if minimum is not None and val < minimum:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"{field} must be >= {minimum}",
            details={"field": field},
        )
    return val


def _opt_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid boolean query value {raw!r}")


async def _json_body(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        if allow_empty:
            return {}
        raise error_for(ErrorCode.SCHEMA_INVALID, "Request body is required")
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise error_for(ErrorCode.SCHEMA_INVALID, "Invalid JSON request body") from None
    if not isinstance(parsed, dict):
        raise error_for(ErrorCode.SCHEMA_INVALID, "Request body must be a JSON object")
    return cast("dict[str, Any]", parsed)


def _bound_client(request: Request) -> tuple[EmbeddedClient, AuthBasis, RequestMeta]:
    basis = request_auth_basis(request)
    meta = request_meta(request)
    core: App = request.app.state.core
    client = core.client(actor=basis.actor, surface=Surface.API)
    if not isinstance(client, EmbeddedClient):
        raise TypeError("HTTP API requires an embedded control-plane client")
    return client.for_request(meta, auth_basis=basis), basis, meta


def _compact(data: Mapping[str, Any], *, keep: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None or k in keep}


def _serialized(result: object) -> dict[str, Any]:
    if hasattr(result, "to_json"):
        return cast("dict[str, Any]", cast("Any", result).to_json())
    if is_dataclass(result) and not isinstance(result, type):
        return asdict(result)
    if isinstance(result, Mapping):
        return dict(cast("Mapping[str, Any]", result))
    raise TypeError(f"Unsupported response payload type: {type(result)!r}")


def _cursor_headers(qmeta: QueryMeta, headers: dict[str, str] | None = None) -> dict[str, str]:
    merged = dict(headers or {})
    if qmeta.events_cursor is not None:
        merged["Planner-Events-Cursor"] = str(qmeta.events_cursor)
    return merged


async def _ask_response(
    request: Request,
    dto: object,
    *,
    etag_from: str | None = None,
) -> Response:
    client, _basis, _meta = _bound_client(request)
    result, qmeta = await run_in_threadpool(client.ask_with_meta, dto)
    payload = _serialized(result)
    headers = _cursor_headers(qmeta)
    if etag_from is not None:
        raw_ver = payload.get(etag_from)
        if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 1:
            etag = encode_etag(raw_ver)
            headers["ETag"] = etag
            inm = parse_if_none_match(request.headers.get("if-none-match"))
            if inm is not None and (inm == "*" or inm == etag):
                return Response(status_code=304, headers=headers)
    return JSONResponse(payload, status_code=200, headers=headers)


async def _dispatch_response(
    request: Request,
    dto: object,
    *,
    status_code: int = 200,
    etag_from: str | None = None,
    etag_path: tuple[str, ...] | None = None,
) -> Response:
    client, _basis, _meta = _bound_client(request)
    result, replayed = await run_in_threadpool(client.dispatch_with_meta, dto)
    payload = _serialized(result)
    headers: dict[str, str] = {}
    if replayed:
        headers["Idempotency-Replayed"] = "true"
    ver: object = None
    if etag_path is not None:
        cur: object = payload
        for key in etag_path:
            cur = cast("Mapping[str, object]", cur).get(key) if isinstance(cur, Mapping) else None
        ver = cur
    elif etag_from is not None:
        ver = payload.get(etag_from)
    if isinstance(ver, int) and not isinstance(ver, bool) and ver >= 1:
        headers["ETag"] = encode_etag(ver)
    return JSONResponse(payload, status_code=status_code, headers=headers)


def _require_scope_permission(
    uow: UnitOfWork,
    basis: AuthBasis,
    scope_id: ScopeId,
    permission: str,
) -> None:
    perms = effective_permissions(uow, basis.actor, scope_id)
    if permission not in perms:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            f"Missing permission {permission!r}",
            details={"permission": permission, "scope_id": str(scope_id)},
        )


def _settings_scope_json(raw_scope: str) -> dict[str, Any]:
    text = raw_scope.replace("%3A", ":").replace("%3a", ":").strip()
    if text == "instance":
        return {"level": "instance"}
    level, sep, raw_id = text.partition(":")
    if not sep or level not in {"workspace", "project", "plan", "run", "host"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid settings scope {raw_scope!r}",
            details={"field": "scope"},
        )
    return {"level": level, "scope_id": str(_uuid(raw_id, "scope"))}


def _cursor_for_workspace(uow: UnitOfWork, workspace_id: WorkspaceId | None) -> int | None:
    if workspace_id is None:
        return None
    return uow.repo(EventReader).head_workspace_seq(workspace_id)


def _cursor_headers_int(cursor: int | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    if cursor is not None:
        headers["Planner-Events-Cursor"] = str(cursor)
    return headers


def _run_wire_status(status: RunStatus) -> str:
    return _TERMINAL_RUN_STATUS_WIRE.get(status, status.value)


def _run_to_view(
    uow: UnitOfWork,
    run: Run,
    tasks: Sequence[RunTask],
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for task in tasks:
        key = task.status.value
        counts[key] = counts.get(key, 0) + 1
    plan_alias = ""
    revision_no: int | None = None
    if run.plan_id is not None:
        try:
            plan = uow.repo(PlanRepository).get(run.plan_id)
            plan_alias = plan.alias
        except NotFound:
            plan_alias = "PLAN"
    if run.revision_id is not None:
        try:
            revision_no = uow.repo(RevisionRepository).get_meta(run.revision_id).revision_no
        except NotFound:
            revision_no = None
    try:
        bundle = uow.repo(ExecutionBundleRepository).get(run.id)
        bundle_digest = bundle.spec_digest
        acceptance_scope = bundle.config_snapshot.get("planner.acceptance_scope")
    except NotFound:
        acceptance_scope = None
        bundle_digest = ""
    finished_at: str | None = (
        run.updated_at.isoformat() if run.status.value in {"completed", "failed", "cancelled"} else None
    )
    return {
        "run_id": str(run.id),
        "project_id": str(run.project_id),
        "revision_id": str(run.revision_id) if run.revision_id else None,
        "acceptance_scope": acceptance_scope,
        "selection": {"acceptance_scope": acceptance_scope, "task_keys": [task.display_key for task in tasks]}
        if acceptance_scope
        else None,
        "kind": run.kind.value,
        "plan_id": None if run.plan_id is None else str(run.plan_id),
        "plan_alias": plan_alias,
        "revision_no": revision_no,
        "status": _run_wire_status(run.status),
        "stop_code": None,
        "unmetered": False,
        "health": {"status": "healthy" if not run.emergency_stopped else "stopped"},
        "counts_by_status": counts,
        "started_at": run.created_at.isoformat(),
        "finished_at": finished_at,
        "review_grouping": "by_task",
        "bundle_digest": bundle_digest,
        "work_policy_default": {},
        "budget_ceiling": None,
        "row_version": run.row_version,
        "emergency_stopped": run.emergency_stopped,
    }


def _manual_check_id(task_id: TaskId, check_key: str) -> UUID:
    return uuid5(_MANUAL_CHECK_NS, f"{task_id}:{check_key}")


def _latest_failed_stage(stages: Sequence[AttemptStage]) -> AttemptStage | None:
    for st in reversed(stages):
        if st.state in {StageState.FAILED, StageState.TIMED_OUT, StageState.CANCELLED}:
            return st
    return None


def _blocking_reason_for_awaiting(
    task: RunTask,
    task_open_requests: Sequence[DecisionRequest],
    stages: Sequence[AttemptStage],
    decisions: Sequence[DecisionRecord],
    checks: Sequence[CheckExecution],
) -> dict[str, Any]:
    if task_open_requests:
        return {
            "code": "WAITING_ANSWER",
            "message": "Ожидается ответ на запрос во входящих.",
            "resolver_role": "owner",
            "open_request_ids": [str(r.id) for r in task_open_requests],
        }
    latest_dec = decisions[-1] if decisions else None
    current_stages = (
        [s for s in stages if s.attempt_id == task.current_attempt_id]
        if task.current_attempt_id is not None
        else list(stages)
    )
    failed_stage = _latest_failed_stage(current_stages)
    failed_checks = [c.check_key for c in checks if c.outcome in {"failed", "error"}]

    if latest_dec is not None and latest_dec.action == "create_followups":
        target = task.display_key.removesuffix("#gate")
        detail = f" ({', '.join(failed_checks)})" if failed_checks else ""
        payload: dict[str, Any] = {
            "code": "FOLLOWUP_REQUIRED",
            "message": (
                f"Проверка{detail} не пройдена на {task.display_key}. "
                f"Требуется доработка (адресат: owner / {target})."
            ),
            "resolver_role": "owner",
            "action": "create_followups",
            "target": target,
            "reason_codes": list(latest_dec.reason_codes),
        }
        if failed_stage is not None:
            payload["stage_id"] = failed_stage.stage_id
            payload["stage_type"] = failed_stage.stage_type
        if failed_checks:
            payload["check_keys"] = failed_checks
        return payload

    reason_codes = list(latest_dec.reason_codes) if latest_dec is not None else []
    error_code = (
        failed_stage.error_code
        if failed_stage is not None and failed_stage.error_code
        else (reason_codes[0] if reason_codes else (latest_dec.blocking_code if latest_dec else None))
    )
    code = error_code or "ACTION_REQUIRED"
    if failed_stage is not None:
        err_text = failed_stage.error_code or failed_stage.outcome_kind or failed_stage.state.value
        message = f"Стадия {failed_stage.stage_id} завершилась с ошибкой ({err_text}). Требуется действие владельца."
    elif latest_dec is not None and latest_dec.blocking_code:
        detail = ", ".join(reason_codes) if reason_codes else latest_dec.blocking_code
        message = f"Задача остановлена ({detail}). Требуется действие владельца."
    else:
        message = "Задача остановлена и требует действия владельца."
    escalated: dict[str, Any] = {
        "code": code,
        "message": message,
        "resolver_role": "owner",
        "action": "owner_intervention",
    }
    if reason_codes:
        escalated["reason_codes"] = reason_codes
    if failed_stage is not None:
        escalated["stage_id"] = failed_stage.stage_id
        escalated["stage_type"] = failed_stage.stage_type
        escalated["error_code"] = failed_stage.error_code or failed_stage.outcome_kind or failed_stage.state.value
    elif error_code is not None:
        escalated["error_code"] = error_code
    if failed_checks:
        escalated["check_keys"] = failed_checks
    return escalated


def _task_blocking_reason(
    task: RunTask,
    open_requests: Sequence[DecisionRequest],
    *,
    stages: Sequence[AttemptStage] = (),
    decisions: Sequence[DecisionRecord] = (),
    checks: Sequence[CheckExecution] = (),
) -> dict[str, Any] | None:
    if task.status is TaskStatus.BLOCKED and task.current_attempt_id is not None:
        current_stages = [s for s in stages if s.attempt_id == task.current_attempt_id]
        failed_stage = _latest_failed_stage(current_stages)
        if task.required_host_id is not None or failed_stage is not None:
            recovery: dict[str, Any] = {
                "code": "RECOVERY_REQUIRED",
                "message": "Проверьте рабочую копию и последнюю попытку. Автоповтор остановлен.",
                "resolver_role": "owner",
                "action": "inspect_and_recover",
            }
            if failed_stage is not None:
                err_text = failed_stage.error_code or failed_stage.outcome_kind or failed_stage.state.value
                recovery["stage_id"] = failed_stage.stage_id
                recovery["stage_type"] = failed_stage.stage_type
                recovery["error_code"] = err_text
                recovery["message"] = (
                    f"Стадия {failed_stage.stage_id} завершилась с ошибкой ({err_text}). "
                    "Проверьте рабочую копию и последнюю попытку. Автоповтор остановлен."
                )
            return recovery
    if task.status is TaskStatus.AWAITING_DECISION:
        task_open = [r for r in open_requests if r.task_id == task.id]
        return _blocking_reason_for_awaiting(task, task_open, stages, decisions, checks)
    if task.status is TaskStatus.MANUAL_PENDING:
        current_stages = (
            [s for s in stages if s.attempt_id == task.current_attempt_id]
            if task.current_attempt_id is not None
            else list(stages)
        )
        latest_checks_stage = next((s for s in reversed(current_stages) if s.stage_type == "run_checks"), None)
        if latest_checks_stage is not None and latest_checks_stage.state in {
            StageState.FAILED,
            StageState.TIMED_OUT,
            StageState.CANCELLED,
        }:
            err_text = (
                latest_checks_stage.error_code
                or latest_checks_stage.outcome_kind
                or latest_checks_stage.state.value
            )
            return {
                "code": err_text,
                "message": (
                    f"Стадия {latest_checks_stage.stage_id} завершилась с ошибкой ({err_text}). "
                    "Требуется действие владельца."
                ),
                "resolver_role": "owner",
                "action": "owner_intervention",
                "stage_id": latest_checks_stage.stage_id,
                "stage_type": latest_checks_stage.stage_type,
                "error_code": err_text,
            }
        return {
            "code": "WAITING_MANUAL_CHECK",
            "message": "Ожидается результат ручной проверки.",
            "resolver_role": "owner",
        }
    if task.status is TaskStatus.REWORK_REQUIRED:
        failed_checks = [c.check_key for c in checks if c.outcome in {"failed", "error"}]
        latest_dec = decisions[-1] if decisions else None
        if failed_checks or (latest_dec is not None and latest_dec.action == "rework"):
            detail = f" ({', '.join(failed_checks)})" if failed_checks else ""
            rework: dict[str, Any] = {
                "code": "REWORK_REQUIRED",
                "message": f"Требуется доработка задачи {task.display_key}{detail}.",
                "resolver_role": "executor",
                "action": "rework",
                "target": task.display_key,
            }
            if failed_checks:
                rework["check_keys"] = failed_checks
            if latest_dec is not None and latest_dec.reason_codes:
                rework["reason_codes"] = list(latest_dec.reason_codes)
            return rework
    if task.status is TaskStatus.FAILED:
        latest_dec = decisions[-1] if decisions else None
        current_stages = (
            [s for s in stages if s.attempt_id == task.current_attempt_id]
            if task.current_attempt_id is not None
            else list(stages)
        )
        failed_stage = _latest_failed_stage(current_stages)
        failed_checks = [c.check_key for c in checks if c.outcome in {"failed", "error"}]
        if failed_checks or failed_stage is not None or latest_dec is not None:
            reason_codes = list(latest_dec.reason_codes) if latest_dec is not None else []
            err_code = (
                failed_stage.error_code
                if failed_stage is not None and failed_stage.error_code
                else (reason_codes[0] if reason_codes else "TASK_FAILED")
            )
            failed_payload: dict[str, Any] = {
                "code": err_code,
                "message": f"Задача {task.display_key} завершилась отказом ({err_code}).",
                "resolver_role": "owner",
                "action": "review_failure",
            }
            if failed_stage is not None:
                failed_payload["stage_id"] = failed_stage.stage_id
                failed_payload["stage_type"] = failed_stage.stage_type
            if failed_checks:
                failed_payload["check_keys"] = failed_checks
            if reason_codes:
                failed_payload["reason_codes"] = reason_codes
            return failed_payload
    return None


def _task_to_view(
    uow: UnitOfWork,
    task: RunTask,
    *,
    open_requests: Sequence[DecisionRequest] = (),
    prerequisites: Sequence[str] | None = None,
) -> dict[str, Any]:
    if prerequisites is None:
        prerequisites = [
            str(e.prerequisite_task_id)
            for e in uow.repo(RunTaskRepository).edges_for_run(task.run_id)
            if e.dependent_task_id == task.id
        ]
    attempt_repo = uow.repo(AttemptRepository)
    stages = attempt_repo.list_stages_for_task(task.id)
    attempt_ids: list[UUID] = []
    seen_attempts: set[UUID] = set()
    if task.current_attempt_id is not None:
        attempt_ids.append(task.current_attempt_id)
        seen_attempts.add(task.current_attempt_id)
    for st in stages:
        if st.attempt_id not in seen_attempts:
            seen_attempts.add(st.attempt_id)
            attempt_ids.append(st.attempt_id)
    attempts_summary: list[dict[str, Any]] = []
    for aid in attempt_ids:
        try:
            att = attempt_repo.get(AttemptId(aid))
            attempts_summary.append(
                {
                    "attempt_id": str(att.id),
                    "attempt_no": att.attempt_no,
                    "state": att.state.value,
                    "started_at": att.started_at.isoformat(),
                    "finished_at": None if att.finished_at is None else att.finished_at.isoformat(),
                }
            )
        except NotFound:
            pass
    attempts_summary.sort(key=lambda a: int(a["attempt_no"]))
    decisions = uow.repo(DecisionRecordRepository).list_for_task(task.id)
    raw_checks = uow.repo(CheckExecutionRepository).list_for_task(task.id)
    if task.current_attempt_id is not None:
        stale_ids = stale_check_ids_for_task(attempt_repo, task, raw_checks)
        latest_checks = tuple({c.check_key: c for c in raw_checks if c.id not in stale_ids}.values())
    else:
        latest_checks = tuple({c.check_key: c for c in raw_checks}.values())
    return {
        "task_id": str(task.id),
        "display_key": task.display_key,
        "kind": task.kind.value,
        "status": task.status.value,
        "blocking_reason": _task_blocking_reason(
            task,
            open_requests,
            stages=stages,
            decisions=decisions,
            checks=latest_checks,
        ),
        "output_digest": task.output_digest,
        "required_host_id": str(task.required_host_id) if task.required_host_id else None,
        "review_mode": task.review_mode,
        "review_profile": task.review_profile,
        "work_policy": None,
        "attempts": attempts_summary,
        "accepted_output_id": str(task.current_attempt_id)
        if task.status is TaskStatus.ACCEPTED and task.current_attempt_id is not None
        else None,
        "check_fix_rounds": task.check_fix_rounds,
        "review_rounds": task.review_rounds,
        "row_version": task.row_version,
        "depends_on": list(prerequisites),
    }


def _revision_check_specs(uow: UnitOfWork, revision_id: RevisionId | None) -> dict[str, dict[str, Any]]:
    if revision_id is None:
        return {}
    try:
        doc = uow.repo(RevisionRepository).get_document(revision_id)
    except NotFound:
        return {}
    raw_checks = doc.get("checks")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_checks, list):
        for entry in raw_checks:
            if not isinstance(entry, Mapping):
                continue
            key = str(entry.get("key", "")).strip()
            owner = str(entry.get("owner", "")).strip()
            if not key:
                continue
            full = f"{owner}:{key}" if owner else key
            info = dict(entry)
            out[full] = info
            out.setdefault(key, info)
    return out


def _frozen_manual_check_specs(uow: UnitOfWork, task: RunTask) -> dict[str, CheckSpec]:
    """Return task-bound manual ``CheckSpec`` definitions from the frozen revision specification."""
    if task.revision_id is None or not task.checks:
        return {}
    try:
        spec = get_revision_specification(uow, task.revision_id)
    except NotFound:
        return {}
    task_check_set = set(task.checks)
    out: dict[str, CheckSpec] = {}
    for chk in spec.checks:
        if chk.kind is not CheckKind.MANUAL:
            continue
        full_key = f"{chk.owner}:{chk.key}" if chk.owner else chk.key
        if full_key in task_check_set:
            out[full_key] = chk
        elif chk.owner == task.display_key and chk.key in task_check_set:
            out[chk.key] = chk
    return out


def _find_pending_manual_check(
    uow: UnitOfWork,
    check_exec_id: UUID,
) -> tuple[RunTask, str, CheckSpec]:
    conn = getattr(uow, "_conn", None)
    task_repo = uow.repo(RunTaskRepository)
    candidate_tasks: list[RunTask] = []
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM planner_execution.run_tasks WHERE status = 'manual_pending'")
            rows = cur.fetchall()
        candidate_tasks = [task_repo.get(TaskId(r[0])) for r in rows]
    else:
        for active_run in uow.repo(RunRepository).list_active(limit=500):
            candidate_tasks.extend(
                t for t in task_repo.list_for_run(active_run.id) if t.status is TaskStatus.MANUAL_PENDING
            )

    attempt_repo = uow.repo(AttemptRepository)
    check_repo = uow.repo(CheckExecutionRepository)
    for t in candidate_tasks:
        if t.status is not TaskStatus.MANUAL_PENDING:
            continue
        manual_specs = _frozen_manual_check_specs(uow, t)
        if not manual_specs:
            continue
        task_checks = check_repo.list_for_task(t.id)
        stale_ids = stale_check_ids_for_task(attempt_repo, t, task_checks)
        recorded_keys = {c.check_key for c in task_checks if c.id not in stale_ids}
        candidate_keys, payload_by_key = _extract_task_pending_manual_checks(
            uow,
            task=t,
            recorded_keys=recorded_keys,
            manual_specs=manual_specs,
        )
        for ck in candidate_keys:
            item_meta = payload_by_key.get(ck, {})
            raw_id = item_meta.get("check_execution_id")
            try:
                resolved_id = UUID(str(raw_id)) if raw_id is not None else _manual_check_id(t.id, ck)
            except ValueError:
                resolved_id = _manual_check_id(t.id, ck)
            if resolved_id == check_exec_id:
                return t, ck, manual_specs[ck]
    raise NotFound(
        ErrorCode.NOT_FOUND,
        f"Pending manual check {check_exec_id} not found",
        details={"check_execution_id": str(check_exec_id)},
    )


def _require_resolver_role(
    uow: UnitOfWork,
    basis: AuthBasis,
    *,
    run: Run,
    required_role_name: str,
    check_key: str,
) -> None:
    try:
        required_role = Role(required_role_name)
    except ValueError:
        required_role = Role.OWNER
    scopes = uow.repo(ScopeRegistry)
    chain_ids = [rec.id for rec in scopes.ancestors(ScopeId(run.project_id))]
    for extra_id in (ScopeId(run.id), *((ScopeId(run.plan_id),) if run.plan_id is not None else ())):
        if extra_id not in chain_ids:
            chain_ids.append(extra_id)
    memberships = uow.repo(MembershipRepository).for_principal(basis.actor.principal_id, chain_ids)
    highest_rank = max((ROLE_RANK.get(m.role, -1) for m in memberships), default=-1)
    if highest_rank < ROLE_RANK[required_role]:
        raise Forbidden(
            ErrorCode.FORBIDDEN,
            f"Manual check {check_key!r} requires role {required_role.value!r} or higher",
            details={"required_role": required_role.value, "check_key": check_key},
        )


def _extract_task_pending_manual_checks(
    uow: UnitOfWork,
    *,
    task: RunTask,
    recorded_keys: set[str],
    manual_specs: Mapping[str, CheckSpec],
) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    if task.current_attempt_id is None:
        return [], {}
    stages = uow.repo(AttemptRepository).list_stages(task.current_attempt_id)
    latest_output_seq = max(
        (
            st.seq
            for st in stages
            if st.stage_type == "agent_step"
            and st.state is StageState.SUCCEEDED
            and st.outcome_kind == "success"
        ),
        default=0,
    )
    latest_checks_by_stage: dict[str, AttemptStage] = {}
    for st in stages:
        if st.stage_type == "run_checks" and (latest_output_seq == 0 or st.seq > latest_output_seq):
            latest_checks_by_stage[st.stage_id] = st
    candidate_keys: list[str] = []
    payload_by_key: dict[str, Mapping[str, Any]] = {}
    for st in latest_checks_by_stage.values():
        if (
            st.state is not StageState.SUCCEEDED
            or st.outcome_kind != "manual_pending"
            or st.result_payload is None
        ):
            continue
        raw_checks = st.result_payload.get("checks")
        if not isinstance(raw_checks, Sequence) or isinstance(raw_checks, (str, bytes)):
            continue
        for raw_item in cast("Sequence[object]", raw_checks):
            if not isinstance(raw_item, Mapping):
                continue
            item = cast("Mapping[str, Any]", raw_item)
            if item.get("outcome") != "manual_pending":
                continue
            ck = str(item.get("check_key", "")).strip()
            if ck and ck in manual_specs and ck not in recorded_keys:
                raw_id = item.get("check_execution_id")
                try:
                    resolved_id = UUID(str(raw_id)) if raw_id is not None else uuid5(st.id, ck)
                except ValueError:
                    resolved_id = uuid5(st.id, ck)
                payload_by_key[ck] = {**item, "check_execution_id": str(resolved_id)}
                if ck not in candidate_keys:
                    candidate_keys.append(ck)
    return candidate_keys, payload_by_key


def _pending_manual_checks_for_run(
    uow: UnitOfWork,
    *,
    run: Run,
    tasks: Sequence[RunTask],
    rev_checks: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    del rev_checks
    items: list[dict[str, Any]] = []
    attempt_repo = uow.repo(AttemptRepository)
    check_repo = uow.repo(CheckExecutionRepository)
    recorded_by_task: dict[TaskId, set[str]] = {}
    for t in tasks:
        task_checks = check_repo.list_for_task(t.id)
        stale_ids = stale_check_ids_for_task(attempt_repo, t, task_checks)
        recorded_by_task[t.id] = {c.check_key for c in task_checks if c.id not in stale_ids}
    for task in tasks:
        if task.status is not TaskStatus.MANUAL_PENDING:
            continue
        recorded = recorded_by_task.get(task.id, set())
        manual_specs = _frozen_manual_check_specs(uow, task)
        if not manual_specs:
            continue
        candidate_keys, payload_by_key = _extract_task_pending_manual_checks(
            uow,
            task=task,
            recorded_keys=recorded,
            manual_specs=manual_specs,
        )
        for ck in candidate_keys:
            spec = manual_specs[ck]
            manual_def = spec.definition if isinstance(spec.definition, ManualDefinition) else None
            item_meta = payload_by_key.get(ck, {})
            raw_exec_id = item_meta.get("check_execution_id")
            try:
                exec_id = UUID(str(raw_exec_id)) if raw_exec_id is not None else _manual_check_id(task.id, ck)
            except ValueError:
                exec_id = _manual_check_id(task.id, ck)
            actor_role = manual_def.actor_role if manual_def is not None else "owner"
            instructions = (
                manual_def.instructions_md
                if manual_def is not None and manual_def.instructions_md
                else str(spec.title or "")
            )
            display_check = ck if ":" in ck else f"{task.display_key}:{ck}"
            items.append(
                {
                    "kind": "manual_check",
                    "state": "open",
                    "request_id": str(exec_id),
                    "revision": task.row_version,
                    "run_id": str(run.id),
                    "plan_id": None if run.plan_id is None else str(run.plan_id),
                    "task_id": str(task.id),
                    "task_display_key": task.display_key,
                    "resolver_role": actor_role,
                    "audience": actor_role,
                    "deadline_at": None,
                    "payload": {
                        "check_execution_id": str(exec_id),
                        "check_key": display_check,
                        "summary": str(spec.title or display_check),
                        "actor_role": actor_role,
                        "instructions": instructions,
                    },
                }
            )
    return items


def _decision_request_wire(
    req: DecisionRequest,
    *,
    run: Run,
    task: RunTask | None,
) -> dict[str, Any]:
    return {
        "kind": "question",
        "state": req.status.value,
        "request_id": str(req.id),
        "revision": req.row_version,
        "run_id": str(req.run_id),
        "plan_id": None if run.plan_id is None else str(run.plan_id),
        "task_id": str(req.task_id),
        "task_display_key": None if task is None else task.display_key,
        "resolver_role": "owner",
        "audience": "owner",
        "deadline_at": None,
        "created_at": req.created_at.isoformat(),
        "answered_at": None if req.answered_at is None else req.answered_at.isoformat(),
        "payload": {
            "question": req.prompt,
            "options": list(req.options),
        },
    }


def _extract_idempotency_receipt(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
) -> dict[str, Any] | None:
    if meta.idempotency_key is None:
        return None
    rec = uow.repo(IdempotencyStore).get(
        workspace_id, basis.actor.principal_id, operation, meta.idempotency_key
    )
    if rec is None:
        return None
    if rec.request_digest != req_digest:
        raise Conflict(
            ErrorCode.IDEMPOTENCY_KEY_REUSED,
            f"Idempotency-Key reused with a different request payload for {operation}",
            details={"operation": operation},
        )
    return dict(cast("Mapping[str, Any]", rec.result))


def _save_idempotency_receipt(
    uow: UnitOfWork,
    *,
    app: App,
    workspace_id: WorkspaceId,
    basis: AuthBasis,
    meta: RequestMeta,
    operation: str,
    req_digest: str,
    response_json: Mapping[str, Any],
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
            result=dict(response_json),
            created_at=app.clock.now(),
            expires_at=app.bus.safe_retry_deadline(),
        )
    )


def _list_project_runs_sync(uow: UnitOfWork, project_id: ProjectId) -> list[Run]:
    run_repo = uow.repo(RunRepository)
    conn = getattr(uow, "_conn", None)
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM planner_execution.runs "
                "WHERE project_id = %s ORDER BY created_at DESC LIMIT 100",
                (project_id,),
            )
            rows = cur.fetchall()
        return [run_repo.get(RunId(row[0])) for row in rows]
    return list(run_repo.list_active_for_project(project_id))


def _list_decision_requests_for_scope(
    uow: UnitOfWork,
    *,
    scope_kind: str,
    scope_id: UUID,
) -> list[DecisionRequest]:
    conn = getattr(uow, "_conn", None)
    inbox = uow.repo(InboxRepository)
    if conn is not None:
        sql = (
            "SELECT id FROM planner_execution.decision_requests "
            "WHERE project_id = %s ORDER BY created_at DESC LIMIT 200"
            if scope_kind == "project"
            else "SELECT id FROM planner_execution.decision_requests "
            "WHERE run_id = %s ORDER BY created_at DESC LIMIT 200"
        )
        with conn.cursor() as cur:
            cur.execute(sql, (scope_id,))
            rows = cur.fetchall()
        return [inbox.get_request(row[0]) for row in rows]
    if scope_kind == "run":
        return list(inbox.list_open_for_run(RunId(scope_id)))
    project = uow.repo(ProjectRepository).get(ProjectId(scope_id))
    results: list[DecisionRequest] = []
    for run in _list_project_runs_sync(uow, project.id):
        results.extend(inbox.list_open_for_run(run.id))
    return results


def _read_config_entries_map(app: App, uow: UnitOfWork, *, scope: ScopeRef) -> dict[str, Any]:
    effective = app.config.effective(uow.repo(ConfigStore), uow.repo(ScopeTree), scope)
    out: dict[str, Any] = {}
    for sec in app.settings.sections():
        for key in sec.keys:
            spec = app.settings.find(key)
            if spec is not None and spec.chain.value == "work":
                out[key] = effective.get(key)
    return out


def _read_attempt_and_stages(
    uow: UnitOfWork,
    attempt_id: AttemptId,
) -> tuple[RunTask, Run, dict[str, Any]]:
    attempt_repo = uow.repo(AttemptRepository)
    attempt = attempt_repo.get(attempt_id)
    run = uow.repo(RunRepository).get(attempt.run_id)
    task = uow.repo(RunTaskRepository).get(attempt.task_id)
    assignment = uow.repo(AssignmentRepository).active_for_task(task.id)
    stages = attempt_repo.list_stages(attempt_id)
    checks = uow.repo(CheckExecutionRepository).list_for_task(task.id)
    reviews = [r for r in uow.repo(ReviewRepository).list_for_task(task.id) if r.attempt_id == attempt.id]
    outputs: list[Any] = []
    if attempt.output_payload:
        raw_out = attempt.output_payload.get("sealed_outputs")
        if isinstance(raw_out, list):
            outputs = list(cast("list[Any]", raw_out))
    payload: dict[str, Any] = {
        "attempt_id": str(attempt.id),
        "attempt_no": attempt.attempt_no,
        "state": attempt.state.value,
        "worker_id": None if assignment is None else str(assignment.worker_id),
        "host_id": None if assignment is None else str(assignment.host_id),
        "started_at": attempt.started_at.isoformat(),
        "finished_at": None if attempt.finished_at is None else attempt.finished_at.isoformat(),
        "end_reason": None,
        "stages": [
            {
                "stage_record_id": str(s.id),
                "stage_id": s.stage_id,
                "stage_type": s.stage_type,
                "round_no": s.round_no,
                "seq": s.seq,
                "mode": s.mode,
                "state": s.state.value,
                "outcome_kind": s.outcome_kind,
                "error_code": s.error_code,
                "started_at": s.started_at.isoformat(),
                "finished_at": None if s.finished_at is None else s.finished_at.isoformat(),
            }
            for s in stages
        ],
        "steps": [],
        "outputs": outputs,
        "checks": [
            {
                "check_execution_id": str(c.id),
                "check_key": c.check_key,
                "check_spec_id": None if c.check_spec_id is None else str(c.check_spec_id),
                "state": c.outcome,
                "outcome": c.outcome,
                "recorded_at": c.recorded_at.isoformat(),
            }
            for c in checks
        ],
        "reviews": [
            {
                "review_id": str(r.id),
                "round_no": idx,
                "profile_key": r.profile,
                "profile": r.profile,
                "verdict": r.verdict.value,
                "open_blockers": r.open_blockers,
                "residual_risk": "none",
                "evidence_refs": [],
                "recorded_at": r.recorded_at.isoformat(),
            }
            for idx, r in enumerate(reviews, start=1)
        ],
        "findings": [],
        "effects": [],
        "recoveries": [],
    }
    return task, run, payload


def build_web_routes(app: App) -> tuple[AsgiRoute, ...]:  # noqa: PLR0915
    """Construct web UI & Playwright API routes backed by the real control plane."""

    async def auth_session(request: Request) -> Response:
        effective_web_auth = getattr(request.app.state, "web_auth", app.web_auth)
        mode = str(effective_web_auth.mode)
        no_store = {"Cache-Control": "no-store"}

        basis = getattr(request.state, "auth_basis", None)
        if isinstance(basis, AuthBasis):
            return JSONResponse(
                _compact(
                    {
                        "authenticated": True,
                        "mode": mode,
                        "auth_method": basis.auth_method,
                        "principal_id": str(basis.actor.principal_id),
                        "kind": basis.actor.kind.value,
                        "display_name": basis.actor.display_name,
                        "session_id": None if basis.session_id is None else str(basis.session_id),
                        "expires_at": (
                            None if basis.session_expires_at is None else basis.session_expires_at.isoformat()
                        ),
                    }
                ),
                status_code=200,
                headers=no_store,
            )

        cookie_secret = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie_secret:
            try:
                cookie_actor, session = await run_in_threadpool(
                    authenticate_session_cookie, app, cookie_secret
                )
            except Unauthenticated:
                pass
            else:
                return JSONResponse(
                    {
                        "authenticated": True,
                        "mode": mode,
                        "auth_method": "session",
                        "principal_id": str(cookie_actor.principal_id),
                        "kind": cookie_actor.kind.value,
                        "display_name": cookie_actor.display_name,
                        "session_id": str(session.id),
                        "expires_at": session.expires_at.isoformat(),
                    },
                    status_code=200,
                    headers=no_store,
                )

        if mode == "none":
            meta = request_meta(request)

            def _resolve_none() -> Any:
                with app.uow_factory(meta, readonly=True) as uow:
                    return resolve_local_owner(uow)

            try:
                local_actor = await run_in_threadpool(_resolve_none)
            except (Unauthenticated, NotFound):
                pass
            else:
                return JSONResponse(
                    {
                        "authenticated": True,
                        "mode": "none",
                        "auth_method": "none",
                        "principal_id": str(local_actor.principal_id),
                        "kind": local_actor.kind.value,
                        "display_name": local_actor.display_name,
                    },
                    status_code=200,
                    headers=no_store,
                )

        return JSONResponse({"authenticated": False, "mode": mode}, status_code=200, headers=no_store)

    async def whoami(request: Request) -> Response:
        scope_id = _opt_uuid(request.query_params.get("scope_id"), "scope_id")
        return await _ask_response(request, WhoAmI(scope_id=scope_id))

    async def list_tokens(request: Request) -> Response:
        q = request.query_params
        dto = ListTokens(
            principal_id=_opt_uuid(q.get("principal_id"), "principal_id"),
            kind=cast("Any", q.get("kind")) if q.get("kind") else None,
            include_inactive=_opt_bool(q.get("include_inactive"), False),
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def rotate_token(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        dto = RotateToken.from_json({**body, "token_id": request.path_params["token_id"]})
        return await _dispatch_response(request, dto)

    async def list_memberships(request: Request) -> Response:
        q = request.query_params
        dto = ListMemberships(
            scope_id=_opt_uuid(q.get("scope_id"), "scope_id"),
            principal_id=_opt_uuid(q.get("principal_id"), "principal_id"),
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def revoke_membership(request: Request) -> Response:
        dto = RevokeMembership(
            scope_id=_uuid(request.path_params["scope_id"], "scope_id"),
            principal_id=_uuid(request.path_params["principal_id"], "principal_id"),
        )
        return await _dispatch_response(request, dto)

    async def disable_principal(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
        dto = DisablePrincipal.from_json(
            {
                **body,
                "principal_id": request.path_params["principal_id"],
                **(
                    {"expected_row_version": version}
                    if version is not None and "expected_row_version" not in body
                    else {}
                ),
            }
        )
        return await _dispatch_response(request, dto)

    async def list_workspace_projects(request: Request) -> Response:
        q = request.query_params
        dto = ListProjects(
            workspace_id=_uuid(request.path_params["workspace_id"], "workspace_id"),
            state=cast("Any", q.get("state")) if q.get("state") else None,
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def create_workspace_project(request: Request) -> Response:
        body = await _json_body(request)
        dto = CreateProject.from_json({**body, "workspace_id": request.path_params["workspace_id"]})
        return await _dispatch_response(request, dto, status_code=201, etag_from="row_version")

    async def list_hosts(request: Request) -> Response:
        q = request.query_params
        dto = ListHosts(
            workspace_id=_opt_uuid(q.get("workspace_id"), "workspace_id"),
            state=cast("Any", q.get("state")) if q.get("state") else None,
            name=q.get("name") or None,
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def get_host(request: Request) -> Response:
        return await _ask_response(request, GetHost(host_id=_uuid(request.path_params["host_id"], "host_id")))

    async def list_workers(request: Request) -> Response:
        q = request.query_params
        dto = ListWorkers(
            workspace_id=_uuid(request.path_params["workspace_id"], "workspace_id"),
            state=cast("Any", q.get("state")) if q.get("state") else None,
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def register_worker(request: Request) -> Response:
        body = await _json_body(request)
        dto = RegisterWorker.from_json({**body, "workspace_id": request.path_params["workspace_id"]})
        return await _dispatch_response(request, dto, status_code=201, etag_from="row_version")

    async def set_worker_state(request: Request) -> Response:
        body = await _json_body(request)
        version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
        dto = SetWorkerState.from_json(
            {
                **body,
                "worker_id": request.path_params["worker_id"],
                **(
                    {"expected_row_version": version}
                    if version is not None and "expected_row_version" not in body
                    else {}
                ),
            }
        )
        return await _dispatch_response(request, dto, etag_from="row_version")

    async def list_workspace_repos(request: Request) -> Response:
        q = request.query_params
        dto = ListRepositories(
            workspace_id=_uuid(request.path_params["workspace_id"], "workspace_id"),
            id_prefix=q.get("id_prefix") or None,
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def list_project_repos(request: Request) -> Response:
        q = request.query_params
        dto = ListProjectRepositories(
            project_id=_uuid(request.path_params["project_id"], "project_id"),
            host_id=_opt_uuid(q.get("host_id"), "host_id"),
        )
        return await _ask_response(request, dto)

    # --- Settings ---

    def _query_scope(request: Request) -> dict[str, Any]:
        raw = request.query_params.get("scope") or "instance"
        return _settings_scope_json(raw)

    async def config_explain(request: Request) -> Response:
        q = request.query_params
        keys_param = q.get("keys")
        dto = ExplainConfig.from_json(
            _compact(
                {
                    "scope": _query_scope(request),
                    "keys": [k for k in keys_param.split(",") if k] if keys_param else None,
                    "section": q.get("section") or None,
                    "include_defaults_only": _opt_bool(q.get("include_defaults_only"), True),
                    "detail": q.get("detail") or "full",
                }
            )
        )
        return await _ask_response(request, dto)

    async def config_effective(request: Request) -> Response:
        q = request.query_params
        keys_param = q.get("keys")
        dto = ExplainConfig.from_json(
            _compact(
                {
                    "scope": _query_scope(request),
                    "keys": [k for k in keys_param.split(",") if k] if keys_param else None,
                    "section": q.get("section") or None,
                    "include_defaults_only": True,
                    "detail": "full",
                }
            )
        )
        return await _ask_response(request, dto)

    async def config_schema(request: Request) -> Response:
        q = request.query_params
        scope_raw = q.get("scope")
        dto = GetSchema.from_json(
            _compact(
                {
                    "section": q.get("section") or None,
                    "scope": _settings_scope_json(scope_raw) if scope_raw else None,
                }
            )
        )
        return await _ask_response(request, dto)

    async def config_entries(request: Request) -> Response:
        q = request.query_params
        scope_raw = q.get("scope")
        dto = ListEntries.from_json(
            _compact(
                {
                    "scope": _settings_scope_json(scope_raw) if scope_raw else None,
                    "level": q.get("level") or None,
                    "key_prefix": q.get("key_prefix") or None,
                    "after": q.get("after") or None,
                    "limit": _opt_int(q.get("limit"), "limit", minimum=1) or 50,
                }
            )
        )
        return await _ask_response(request, dto)

    async def config_export(request: Request) -> Response:
        q = request.query_params
        dto = ExportConfig.from_json(
            _compact(
                {
                    "scope": _query_scope(request),
                    "format": q.get("format") or "json",
                    "portable_only": _opt_bool(q.get("portable_only"), True),
                }
            )
        )
        return await _ask_response(request, dto)

    async def config_history(request: Request) -> Response:
        q = request.query_params
        scope_raw = q.get("scope")
        dto = GetHistory.from_json(
            _compact(
                {
                    "scope": _settings_scope_json(scope_raw) if scope_raw else None,
                    "key": q.get("key") or None,
                    "after": q.get("after") or None,
                    "limit": _opt_int(q.get("limit"), "limit", minimum=1) or 50,
                }
            )
        )
        return await _ask_response(request, dto)

    async def config_import(request: Request) -> Response:
        body = await _json_body(request)
        dto = ImportConfig.from_json(_compact(body, keep=frozenset({"document"})))
        return await _dispatch_response(request, dto)

    def _entry_expected_version(request: Request) -> int | None:
        inm = parse_if_none_match(request.headers.get("if-none-match"))
        if inm == "*":
            return 0
        return parse_if_match(request.headers.get("if-match"), required=False)

    async def config_set_entry(request: Request) -> Response:
        body = await _json_body(request)
        scope = _settings_scope_json(request.path_params["scope"])
        key = request.path_params["key"]
        expected = body.get("expected_row_version")
        if expected is None:
            expected = _entry_expected_version(request)
        dto = SetValue.from_json(
            _compact(
                {
                    "scope": scope,
                    "key": key,
                    "value": body.get("value"),
                    "mode": body.get("mode", "set"),
                    "locked": body.get("locked"),
                    "reason": body.get("reason", ""),
                    "confirmed": bool(body.get("confirmed", False)),
                    "expected_row_version": expected,
                },
                keep=frozenset({"value"}),
            )
        )
        return await _dispatch_response(request, dto, etag_path=("entry", "row_version"))

    async def config_remove_entry(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        expected = body.get("expected_row_version") or parse_if_match(
            request.headers.get("if-match"), required=False
        )
        dto = RemoveValue.from_json(
            _compact(
                {
                    "scope": _settings_scope_json(request.path_params["scope"]),
                    "key": request.path_params["key"],
                    "expected_row_version": expected,
                    "reason": body.get("reason", ""),
                    "confirmed": bool(body.get("confirmed", False)),
                }
            )
        )
        return await _dispatch_response(request, dto)

    async def config_unset_entry(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        expected = body.get("expected_row_version")
        if expected is None:
            expected = _entry_expected_version(request)
        dto = UnsetValue.from_json(
            _compact(
                {
                    "scope": _settings_scope_json(request.path_params["scope"]),
                    "key": request.path_params["key"],
                    "expected_row_version": expected,
                    "reason": body.get("reason", ""),
                    "confirmed": bool(body.get("confirmed", False)),
                }
            )
        )
        return await _dispatch_response(request, dto, etag_path=("entry", "row_version"))

    async def config_lock_entry(request: Request, *, lock: bool) -> Response:
        body = await _json_body(request, allow_empty=True)
        expected = body.get("expected_row_version") or parse_if_match(
            request.headers.get("if-match"), required=False
        )
        scope_map = _settings_scope_json(request.path_params["scope"])
        scope_id = _opt_uuid(scope_map.get("scope_id"), "scope")
        level = cast("Literal['instance', 'workspace', 'project', 'plan', 'run', 'host']", scope_map["level"])
        reason = str(body.get("reason", ""))
        confirmed = bool(body.get("confirmed", False))
        dto: object = (
            LockValue(
                scope=LockValueScope(level=level, scope_id=scope_id),
                key=request.path_params["key"],
                expected_row_version=expected,
                reason=reason,
                confirmed=confirmed,
            )
            if lock
            else UnlockValue(
                scope=UnlockValueScope(level=level, scope_id=scope_id),
                key=request.path_params["key"],
                expected_row_version=expected,
                reason=reason,
                confirmed=confirmed,
            )
        )
        return await _dispatch_response(request, dto, etag_path=("entry", "row_version"))

    # --- Artifacts ---

    async def list_files(request: Request) -> Response:
        q = request.query_params
        dto = ListFiles(
            workspace_id=_uuid(q.get("workspace_id"), "workspace_id"),
            project_id=_opt_uuid(q.get("project_id"), "project_id"),
            state=cast("Any", q.get("state")) if q.get("state") else None,
            origin=cast("Any", q.get("origin")) if q.get("origin") else None,
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def add_project_file(request: Request) -> Response:
        body = await _json_body(request)
        project_id = _uuid(request.path_params["project_id"], "project_id")
        if "workspace_id" not in body or not body["workspace_id"]:
            client, _basis, _meta = _bound_client(request)
            proj = cast("Any", await run_in_threadpool(client.ask, GetProject(project_id=project_id)))
            body["workspace_id"] = str(proj.workspace_id)
        body["project_id"] = str(project_id)
        dto = AddFile.from_json(body)
        return await _dispatch_response(request, dto, status_code=201, etag_from="row_version")

    async def add_workspace_file(request: Request) -> Response:
        body = await _json_body(request)
        body["workspace_id"] = request.path_params["workspace_id"]
        dto = AddFile.from_json(body)
        return await _dispatch_response(request, dto, status_code=201, etag_from="row_version")

    async def get_file(request: Request) -> Response:
        dto = GetFile(file_id=_uuid(request.path_params["file_id"], "file_id"))
        return await _ask_response(request, dto, etag_from="row_version")

    async def list_file_versions(request: Request) -> Response:
        q = request.query_params
        dto = ListFileVersions(
            file_id=_uuid(request.path_params["file_id"], "file_id"),
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def add_file_version(request: Request) -> Response:
        body = await _json_body(request)
        version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
        dto = AddFileVersion.from_json(
            {
                **body,
                "file_id": request.path_params["file_id"],
                **(
                    {"expected_row_version": version}
                    if version is not None and "expected_row_version" not in body
                    else {}
                ),
            }
        )
        return await _dispatch_response(request, dto, status_code=201)

    async def get_file_version(request: Request) -> Response:
        dto = GetFileVersion(file_version_id=_uuid(request.path_params["file_version_id"], "file_version_id"))
        return await _ask_response(request, dto)

    async def get_file_version_content(request: Request) -> Response:
        fv_id = _uuid(request.path_params["file_version_id"], "file_version_id")
        client, _basis, _meta = _bound_client(request)

        def _load() -> tuple[bytes, str, str, str, int | None]:
            fv_view, qmeta = client.ask_with_meta(GetFileVersion(file_version_id=fv_id))
            meta_view = cast("Any", fv_view)
            stream = client.open_file_version_content(FileVersionId(fv_id))
            try:
                content = stream.read()
            finally:
                stream.close()
            media = str(
                meta_view.detected_media_type or meta_view.declared_media_type or "application/octet-stream"
            )
            return (
                content,
                str(meta_view.digest),
                media,
                str(meta_view.original_filename),
                qmeta.events_cursor,
            )

        raw_bytes, digest, media_type, filename, cursor = await run_in_threadpool(_load)
        etag = encode_etag(digest)
        headers = _cursor_headers_int(
            cursor,
            {
                "ETag": etag,
                "Content-Disposition": f'attachment; filename="{filename.replace(chr(34), "")}"',
                "X-Content-Type-Options": "nosniff",
            },
        )
        inm = parse_if_none_match(request.headers.get("if-none-match"))
        if inm is not None and (inm == "*" or inm == etag):
            return Response(status_code=304, headers=headers)
        return Response(content=raw_bytes, status_code=200, headers=headers, media_type=media_type)

    async def trash_or_restore_file(request: Request, *, trash: bool) -> Response:
        body = await _json_body(request, allow_empty=True)
        version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
        file_id = request.path_params["file_id"]
        payload = {
            **body,
            "file_id": file_id,
            **(
                {"expected_row_version": version}
                if version is not None and "expected_row_version" not in body
                else {}
            ),
        }
        dto = TrashFile.from_json(payload) if trash else RestoreFile.from_json(payload)
        return await _dispatch_response(request, dto, etag_from="row_version")

    # --- Extensions ---

    def _extension_summary(view: ResourceVersionView) -> dict[str, Any]:
        return {
            "resource_version_id": str(view.resource_version_id),
            "kind": view.kind.value,
            "key": view.key,
            "version": view.version,
            "digest": view.digest,
            "pack_version_id": str(view.pack_version_id),
            "quarantined": False,
        }

    async def list_extensions_resources(request: Request) -> Response:
        kind_raw = request.query_params.get("kind")
        builtin = load_builtin_resources(builtin_resources_root())
        items: list[dict[str, Any]] = []
        target_kinds = [ResourceKind(kind_raw)] if kind_raw else list(ResourceKind)
        for kind in target_kinds:
            group = {
                ResourceKind.AGENT_PROFILE: builtin.agent_profiles,
                ResourceKind.WORKFLOW: builtin.workflows,
                ResourceKind.SKILL: builtin.skills,
                ResourceKind.PLAN_TEMPLATE: builtin.plan_templates,
            }.get(kind, {})
            for key in sorted(group):
                view = builtin_resource_view(kind, key, include_bodies=False)
                if view is not None:
                    items.append(_extension_summary(view))
        return JSONResponse({"items": items, "next_cursor": None}, status_code=200)

    async def resolve_extension_resource(request: Request) -> Response:
        q = request.query_params
        kind = ResourceKind(q.get("kind") or "plan_template")
        key = (q.get("key") or "").strip()
        view = builtin_resource_view(kind, key, include_bodies=True)
        if view is None:
            raise NotFound(
                ErrorCode.NOT_FOUND,
                f"Extension resource {kind.value}:{key} not found",
                details={"kind": kind.value, "key": key},
            )
        chosen = view.to_json()
        return JSONResponse(
            {"chosen": chosen, "candidates": [_extension_summary(view)], "diagnostics": []},
            status_code=200,
        )

    # --- Planning ---

    async def list_project_plans(request: Request) -> Response:
        q = request.query_params
        dto = ListPlans(
            project_id=_uuid(request.path_params["project_id"], "project_id"),
            state=cast("Any", q.get("state") or "active"),
            purpose=cast("Any", q.get("purpose") or "standard"),
            after=q.get("after") or None,
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def create_project_plan(request: Request) -> Response:
        body = await _json_body(request)
        dto = CreatePlan.from_json({**body, "project_id": request.path_params["project_id"]})
        return await _dispatch_response(request, dto, status_code=201, etag_from="row_version")

    async def resolve_plan(request: Request) -> Response:
        q = request.query_params
        dto = ResolvePlanRef(
            project_id=_uuid(q.get("project_id"), "project_id"),
            ref=str(q.get("ref", "")),
            follow_supersedes=_opt_bool(q.get("follow_supersedes"), True),
        )
        return await _ask_response(request, dto)

    async def list_plan_drafts(request: Request) -> Response:
        q = request.query_params
        dto = ListDrafts(
            plan_id=_uuid(request.path_params["plan_id"], "plan_id"),
            state=cast("Any", q.get("state") or "open"),
        )
        return await _ask_response(request, dto)

    async def save_draft_changes(request: Request) -> Response:
        body = await _json_body(request)
        version = parse_if_match(
            request.headers.get("if-match"),
            required="expected_edit_version" not in body,
        )
        dto = SaveDraft.from_json(
            {
                **body,
                "plan_id": request.path_params["plan_id"],
                "draft_id": request.path_params["draft_id"],
                **(
                    {"expected_edit_version": version}
                    if version is not None and "expected_edit_version" not in body
                    else {}
                ),
            }
        )
        return await _dispatch_response(request, dto, etag_from="edit_version")

    async def validate_draft(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        version = body.get("expected_edit_version") or parse_if_match(
            request.headers.get("if-match"), required=True
        )
        dto = ValidateDraft.from_json(
            {
                "plan_id": request.path_params["plan_id"],
                "draft_id": request.path_params["draft_id"],
                "expected_edit_version": version,
                **({"document": body["document"]} if "document" in body else {}),
                **({"min_severity": body["min_severity"]} if "min_severity" in body else {}),
            }
        )
        return await _ask_response(request, dto)

    async def preview_publication(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        version = body.get("expected_edit_version") or parse_if_match(
            request.headers.get("if-match"), required=True
        )
        dto = PreviewPublication(
            plan_id=_uuid(request.path_params["plan_id"], "plan_id"),
            draft_id=_uuid(request.path_params["draft_id"], "draft_id"),
            expected_edit_version=int(cast("Any", version)),
        )
        return await _ask_response(request, dto)

    async def abandon_draft(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        version = body.get("expected_edit_version") or parse_if_match(
            request.headers.get("if-match"), required=True
        )
        dto = AbandonDraft(
            plan_id=_uuid(request.path_params["plan_id"], "plan_id"),
            draft_id=_uuid(request.path_params["draft_id"], "draft_id"),
            expected_edit_version=int(cast("Any", version)),
        )
        return await _dispatch_response(request, dto)

    async def publish_draft(request: Request) -> Response:
        body = await _json_body(request)
        version = parse_if_match(
            request.headers.get("if-match"),
            required="expected_edit_version" not in body,
        )
        dto = PublishRevision.from_json(
            _compact(
                {
                    **body,
                    "plan_id": request.path_params["plan_id"],
                    "draft_id": request.path_params["draft_id"],
                    **(
                        {"expected_edit_version": version}
                        if version is not None and "expected_edit_version" not in body
                        else {}
                    ),
                }
            )
        )
        return await _dispatch_response(request, dto, status_code=201)

    async def rebase_draft(request: Request) -> Response:
        body = await _json_body(request, allow_empty=True)
        version = body.get("expected_edit_version") or parse_if_match(
            request.headers.get("if-match"), required=True
        )
        dto = RebaseDraft.from_json(
            {
                **body,
                "plan_id": request.path_params["plan_id"],
                "draft_id": request.path_params["draft_id"],
                "expected_edit_version": version,
            }
        )
        return await _dispatch_response(request, dto, etag_from="edit_version")

    async def restore_revision(request: Request) -> Response:
        body = await _json_body(request)
        dto = RestoreRevision.from_json({**body, "plan_id": request.path_params["plan_id"]})
        return await _dispatch_response(request, dto)

    async def list_revisions(request: Request) -> Response:
        q = request.query_params
        dto = ListRevisions(
            plan_id=_uuid(request.path_params["plan_id"], "plan_id"),
            before=_opt_int(q.get("before"), "before", minimum=1),
            limit=_opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await _ask_response(request, dto)

    async def get_revision(request: Request) -> Response:
        q = request.query_params
        include = q.get("include") or ""
        dto = GetRevision(
            plan_id=_uuid(request.path_params["plan_id"], "plan_id"),
            revision_id=_uuid(request.path_params["revision_id"], "revision_id"),
            include_document=True,
            include_tree=(include == "tree") or _opt_bool(q.get("include_tree"), False),
        )
        return await _ask_response(request, dto)

    def _source_params(request: Request) -> dict[str, Any]:
        q = request.query_params
        rev = request.path_params.get("revision_id") or q.get("revision_id")
        draft = request.path_params.get("draft_id") or q.get("draft_id")
        ver = _opt_int(q.get("expected_edit_version"), "expected_edit_version", minimum=1)
        out: dict[str, Any] = {"plan_id": request.path_params["plan_id"]}
        if rev is not None:
            out["revision_id"] = rev
        if draft is not None:
            out["draft_id"] = draft
        if ver is not None:
            out["expected_edit_version"] = ver
        return out

    async def diff_source(request: Request) -> Response:
        q = request.query_params
        params = _source_params(request)
        against = q.get("against") or q.get("from_revision_id")
        dto = DiffRevisions.from_json(
            {
                "plan_id": params["plan_id"],
                **({"to_revision_id": params["revision_id"]} if "revision_id" in params else {}),
                **({"draft_id": params["draft_id"]} if "draft_id" in params else {}),
                **(
                    {"expected_edit_version": params["expected_edit_version"]}
                    if "expected_edit_version" in params
                    else {}
                ),
                **({"from_revision_id": against} if against else {}),
            }
        )
        return await _ask_response(request, dto)

    async def stats_source(request: Request) -> Response:
        return await _ask_response(request, PlanStats.from_json(_source_params(request)))

    async def ready_preview_source(request: Request) -> Response:
        q = request.query_params
        params = _source_params(request)
        assume_done = q.getlist("assume_done")
        assume_granted = q.getlist("assume_granted")
        if assume_done:
            params["assume_done"] = assume_done
        if assume_granted:
            params["assume_granted"] = assume_granted
        if q.get("limit"):
            params["limit"] = _opt_int(q.get("limit"), "limit", minimum=1)
        return await _ask_response(request, ReadyPreview.from_json(params))

    async def export_source(request: Request) -> Response:
        return await _ask_response(request, ExportSpecification.from_json(_source_params(request)))

    async def simulate_source(request: Request) -> Response:
        params = _source_params(request)
        tps = _opt_int(request.query_params.get("tokens_per_second"), "tokens_per_second", minimum=1)
        if tps is not None:
            params["tokens_per_second"] = tps
        return await _ask_response(request, Simulate.from_json(params))

    async def get_entity_source(request: Request) -> Response:
        params = _source_params(request)
        params["ref"] = request.path_params["ref"]
        return await _ask_response(request, GetEntity.from_json(params))

    async def list_entities(request: Request) -> Response:
        q = request.query_params
        params = _source_params(request)
        kinds_raw = q.get("kinds")
        if kinds_raw:
            params["kinds"] = [k for k in kinds_raw.split(",") if k]
        after_raw = q.get("after")
        if after_raw:
            params["after"] = after_raw
        if q.get("limit"):
            params["limit"] = _opt_int(q.get("limit"), "limit", minimum=1)
        return await _ask_response(request, ListEntities.from_json(params))

    async def read_plan_text(request: Request) -> Response:
        q = request.query_params
        params = _source_params(request)
        params["target"] = q.get("target") or ""
        params["pointer"] = q.get("pointer") or ""
        if q.get("offset_bytes") is not None:
            params["offset_bytes"] = _opt_int(q.get("offset_bytes"), "offset_bytes", minimum=0) or 0
        if q.get("max_bytes") is not None:
            params["max_bytes"] = _opt_int(q.get("max_bytes"), "max_bytes", minimum=1) or 4096
        return await _ask_response(request, ReadText.from_json(params))

    # --- Execution & Inbox ---

    async def revision_readiness(request: Request) -> Response:
        plan_id = PlanId(_uuid(request.path_params["plan_id"], "plan_id"))
        revision_id = RevisionId(_uuid(request.path_params["revision_id"], "revision_id"))
        body = await _json_body(request, allow_empty=True)
        inputs = _parse_execution_inputs(body)
        _client, basis, meta = _bound_client(request)

        def _check() -> dict[str, Any]:
            now = app.clock.now()
            with app.uow_factory(meta, readonly=False) as uow:
                plan = uow.repo(PlanRepository).get(plan_id)
                _require_scope_permission(uow, basis, ScopeId(plan.project_id), "plan.read")
                rev_repo = uow.repo(RevisionRepository)
                rev_meta = rev_repo.get_meta(revision_id)
                if rev_meta.plan_id != plan.id:
                    raise NotFound(
                        ErrorCode.NOT_FOUND,
                        "Revision not found",
                        details={"revision_id": str(revision_id)},
                    )
                raw_doc = rev_repo.get_document(revision_id)
                doc = specification_doc_from_json(raw_doc)
                spec_model, parse_findings = from_document(cast("Any", doc))

                scopes = uow.repo(ScopeRegistry)
                try:
                    scope_chain = scopes.ancestors(ScopeId(plan.id))
                except NotFound:
                    scope_chain = scopes.ancestors(ScopeId(plan.project_id))
                effective_cfg = app.config.effective(
                    uow.repo(ConfigStore),
                    uow.repo(ScopeTree),
                    ScopeRef(scope_chain[-1].kind, scope_chain[-1].id),
                )
                validation_report = validate_published_revision(
                    uow,
                    revision_id,
                    scope_chain=scope_chain,
                    config=effective_cfg,
                    now=now,
                )

                findings_json: list[dict[str, Any]] = [
                    {
                        "code": found.code,
                        "severity": found.severity.value,
                        "message": found.message,
                        "entity_key": found.entity_key,
                        "entity_id": None if found.entity_id is None else str(found.entity_id),
                        "pointer": found.pointer,
                        "details": dict(found.details),
                    }
                    for found in (*parse_findings, *validation_report.findings)
                ]
                findings_json.extend(
                    {
                        "code": f"rule_failure:{failure.rule}",
                        "severity": "error",
                        "message": failure.message,
                        "entity_key": None,
                        "entity_id": None,
                        "pointer": None,
                        "details": {
                            "rule": failure.rule,
                            "error_type": failure.error_type,
                            "plugin": failure.plugin,
                        },
                    }
                    for failure in validation_report.rule_failures
                )

                calibration = resolve_calibration(spec_model, inputs.overrides)
                selected_keys: tuple[str, ...] = ()
                all_keys: tuple[str, ...] = ()
                try:
                    graph = compile_execution_graph(spec_model, rev_meta.id)
                    compiled = compile_revision_to_execution_spec(
                        spec_model, rev_meta, calibration=calibration
                    )
                except PlannerError as exc:
                    findings_json.append(
                        {
                            "code": exc.code.value.lower(),
                            "severity": "error",
                            "message": exc.message,
                            "entity_key": None,
                            "entity_id": None,
                            "pointer": None,
                            "details": dict(exc.details),
                        }
                    )
                else:
                    all_keys = tuple(t.task_key for t in compiled.tasks)
                    task_phase_by_key = {node.task_key: node.phase_key for node in graph.tasks}
                    valid_phases = frozenset(p.key for p in spec_model.phases)
                    selected_keys, sel_findings = _resolve_selected_tasks(
                        compiled,
                        task_phase_by_key=task_phase_by_key,
                        valid_phases=valid_phases,
                        inputs=inputs,
                    )
                    findings_json.extend(sel_findings)
                    findings_json.extend(calibration_findings(graph, selected_keys, calibration, spec_model))
                    selected_phases = {task_phase_by_key[k] for k in selected_keys if k in task_phase_by_key}
                    skeleton_phases = {
                        p.key for p in spec_model.phases if p.design_state is DesignState.SKELETON
                    }
                    blocked_skeletons = selected_phases & skeleton_phases
                    if blocked_skeletons:
                        for item in findings_json:
                            if (
                                item.get("code") == "phase_skeleton"
                                and item.get("entity_key") in blocked_skeletons
                            ):
                                item["severity"] = "error"
                        existing_skel = {
                            item.get("entity_key")
                            for item in findings_json
                            if item.get("code") == "phase_skeleton" and item.get("severity") == "error"
                        }
                        findings_json.extend(
                            {
                                "code": "phase_skeleton",
                                "severity": "error",
                                "message": (
                                    f"phase {pkey} is a skeleton; execution readiness refuses its tasks"
                                ),
                                "entity_key": pkey,
                                "entity_id": None,
                                "pointer": None,
                                "details": {"phase": pkey},
                            }
                            for pkey in sorted(blocked_skeletons - existing_skel)
                        )

                has_errors = any(f.get("severity") == "error" for f in findings_json)
                has_warnings = any(f.get("severity") == "warning" for f in findings_json)
                status: Literal["ready", "ready_with_advisories", "not_ready"] = (
                    "not_ready" if has_errors else "ready_with_advisories" if has_warnings else "ready"
                )
                digest_basis = inputs.digest_payload(
                    plan_id=plan.id,
                    revision_id=revision_id,
                    revision_digest=rev_meta.content_digest,
                )
                inputs_digest = canonical_digest(digest_basis)
                start_request_digest = inputs_digest
                report_id = app.ids.new_id()
                # Shared, principal-bound receipt. A different API process can start this revision.
                uow.repo(IdempotencyStore).put(
                    IdempotencyReceipt(
                        workspace_id=plan.workspace_id,
                        principal_id=basis.actor.principal_id,
                        operation=_READINESS_OPERATION,
                        key=str(report_id),
                        request_digest=inputs_digest,
                        result={"status": status, "selected_task_keys": list(selected_keys)},
                        created_at=now,
                        expires_at=now + _READINESS_TTL,
                    )
                )
                uow.commit()
                return {
                    "report_id": str(report_id),
                    "expires_at": (now + _READINESS_TTL).isoformat(),
                    "status": status,
                    "findings": findings_json,
                    "estimate": {
                        "task_count": len(selected_keys),
                        "estimated_tokens": len(selected_keys) * 1000,
                    },
                    "inputs_digest": inputs_digest,
                    "start_request_digest": start_request_digest,
                    "selected_task_keys": list(selected_keys),
                    "acceptance_scope": "revision" if all_keys and all_keys == selected_keys else "selection",
                    "work_policies": {},
                    "calibration": calibration.snapshot(),
                }

        return JSONResponse(await run_in_threadpool(_check), status_code=200)

    async def start_plan_run(request: Request) -> Response:
        plan_id = PlanId(_uuid(request.path_params["plan_id"], "plan_id"))
        body = await _json_body(request)
        revision_id = RevisionId(_uuid(body.get("revision_id"), "revision_id"))
        raw_report_id = body.get("readiness_report_id")
        if raw_report_id is None:
            raise PreconditionFailed(
                ErrorCode.READINESS_REQUIRED,
                "readiness_report_id is required to start a planned run",
                details={"field": "readiness_report_id"},
            )
        readiness_report_id = _uuid(raw_report_id, "readiness_report_id")
        inputs = _parse_execution_inputs(body)
        _client, basis, meta = _bound_client(request)
        # A fresh preview of the same request has a different receipt but the same intent.
        req_digest = str(
            canonical_digest(
                {
                    "plan_id": str(plan_id),
                    "request": {k: v for k, v in body.items() if k != "readiness_report_id"},
                }
            )
        )

        def _start() -> tuple[dict[str, Any], bool]:
            now = app.clock.now()
            with app.uow_factory(meta, readonly=False) as uow:
                plan = uow.repo(PlanRepository).get(plan_id)
                _require_scope_permission(uow, basis, ScopeId(plan.project_id), "run.start")
                replayed = _extract_idempotency_receipt(
                    uow,
                    workspace_id=plan.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.start_planned_run",
                    req_digest=req_digest,
                )
                if replayed is not None:
                    return replayed, True

                rev_repo = uow.repo(RevisionRepository)
                rev_meta = rev_repo.get_meta(revision_id)
                if rev_meta.plan_id != plan.id:
                    raise NotFound(
                        ErrorCode.NOT_FOUND,
                        "Revision not found",
                        details={"revision_id": str(revision_id)},
                    )

                report = uow.repo(IdempotencyStore).get(
                    plan.workspace_id,
                    basis.actor.principal_id,
                    _READINESS_OPERATION,
                    str(readiness_report_id),
                )
                if report is None:
                    raise PreconditionFailed(
                        ErrorCode.READINESS_REQUIRED,
                        "Readiness report not found; re-run readiness check",
                        details={"readiness_report_id": str(readiness_report_id)},
                    )
                expected_start_digest = canonical_digest(
                    inputs.digest_payload(
                        plan_id=plan.id,
                        revision_id=revision_id,
                        revision_digest=rev_meta.content_digest,
                    )
                )
                if report.request_digest != expected_start_digest:
                    raise PreconditionFailed(
                        ErrorCode.READINESS_REQUIRED,
                        "Start run inputs do not match the validated readiness report",
                        details={"readiness_report_id": str(readiness_report_id)},
                    )
                if report.result["status"] not in ("ready", "ready_with_advisories"):
                    raise PreconditionFailed(
                        ErrorCode.PLAN_NOT_READY,
                        "Cannot start run: readiness report status is not_ready",
                        details={"readiness_report_id": str(readiness_report_id)},
                    )

                raw_doc = rev_repo.get_document(revision_id)
                spec_model, _findings = from_document(cast("Any", specification_doc_from_json(raw_doc)))
                graph = compile_execution_graph(spec_model, rev_meta.id)
                calibration = resolve_calibration(spec_model, inputs.overrides)
                compiled = compile_revision_to_execution_spec(spec_model, rev_meta, calibration=calibration)
                selected_keys = cast("list[str]", report.result["selected_task_keys"])
                selected_set = frozenset(selected_keys)
                filtered_spec = _subset_execution_spec(compiled, selected_set)
                try:
                    record = uow.repo(ScopeRegistry).ancestors(ScopeId(plan.id))[-1]
                    scope = ScopeRef(record.kind, record.id)
                except NotFound:
                    scope = ScopeRef(ScopeKind.PROJECT, ScopeId(plan.project_id))
                cfg = _read_config_entries_map(app, uow, scope=scope)
                cfg["planner.calibration"] = calibration.snapshot()
                cfg["planner.review_independence"] = {
                    item.key: item.review.independence
                    for item in spec_model.items
                    if isinstance(item.review, RequiredReview)
                }
                cfg["planner.review_caps"] = review_caps(spec_model, graph, selected_set)
                cfg["planner.policy"] = calibration.policy()
                entity_bindings = {
                    node.task_key: (node.entity_id, node.entity_kind.value)
                    for node in graph.tasks
                    if node.task_key in selected_set
                }
                run_id = RunId(app.ids.new_id())
                run_scope_id = ScopeId(run_id)
                uow.repo(ScopeRegistry).create(
                    run_scope_id,
                    ScopeKind.RUN,
                    parent=scope.id,
                    workspace_id=plan.workspace_id,
                )
                run, bundle, tasks = start_planned_run(
                    uow,
                    workspace_id=plan.workspace_id,
                    project_id=plan.project_id,
                    scope_id=run_scope_id,
                    run_id=run_id,
                    plan_id=plan.id,
                    revision_id=revision_id,
                    spec=filtered_spec,
                    created_by=basis.actor.principal_id,
                    ids=app.ids,
                    now=now,
                    config_snapshot=cfg,
                    policy_digest=canonical_digest(
                        {"policy": cfg["planner.policy"], "caps": cfg["planner.review_caps"]}
                    ),
                    max_units=calibration.max_units,
                    entity_bindings=entity_bindings,
                )
                ready_ids = schedule_ready_tasks(uow, run_id=run.id, now=now)
                res: dict[str, Any] = {
                    "run_id": str(run.id),
                    "status": _run_wire_status(run.status),
                    "task_count": len(tasks),
                    "ready_task_ids": [str(tid) for tid in ready_ids],
                    "bundle_digest": str(bundle.spec_digest),
                    "calibration": calibration.snapshot(),
                    "acceptance_scope": bundle.config_snapshot["planner.acceptance_scope"],
                    "selected_task_keys": list(selected_keys),
                    "queued": True,
                }
                _save_idempotency_receipt(
                    uow,
                    app=app,
                    workspace_id=plan.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.start_planned_run",
                    req_digest=req_digest,
                    response_json=res,
                )
                uow.commit()
                return res, False

        payload, replayed = await run_in_threadpool(_start)
        headers = {"Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(payload, status_code=201, headers=headers)

    async def list_project_runs(request: Request) -> Response:
        project_id = ProjectId(_uuid(request.path_params["project_id"], "project_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                _require_scope_permission(uow, basis, ScopeId(project_id), "run.read")
                project = uow.repo(ProjectRepository).get(project_id)
                runs = _list_project_runs_sync(uow, project_id)
                task_repo = uow.repo(RunTaskRepository)
                items = [_run_to_view(uow, r, task_repo.list_for_run(r.id)) for r in runs]
                return {"items": items, "next": None}, _cursor_for_workspace(uow, project.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def execution_detail(request: Request) -> Response:
        q = request.query_params
        raw_run = _opt_uuid(q.get("run_id"), "run_id")
        raw_task = _opt_uuid(q.get("task_id"), "task_id")
        raw_attempt = _opt_uuid(q.get("attempt_id"), "attempt_id")
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run_repo = uow.repo(RunRepository)
                if raw_attempt is not None:
                    attempt = uow.repo(AttemptRepository).get(AttemptId(raw_attempt))
                    run = run_repo.get(attempt.run_id)
                elif raw_task is not None:
                    task = uow.repo(RunTaskRepository).get(TaskId(raw_task))
                    run = run_repo.get(task.run_id)
                elif raw_run is not None:
                    run = run_repo.get(RunId(raw_run))
                else:
                    raise ValidationFailed(
                        ErrorCode.SCHEMA_INVALID,
                        "run_id, task_id, or attempt_id required",
                    )
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                return {
                    "run_id": str(run.id),
                    "workspace_id": str(run.workspace_id),
                    "project_id": str(run.project_id),
                    "plan_id": None if run.plan_id is None else str(run.plan_id),
                    "revision_id": None if run.revision_id is None else str(run.revision_id),
                    "row_version": run.row_version,
                }, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def control_run(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        verb = str(request.scope["path"]).rstrip("/").rsplit("/", 1)[-1]
        _client, basis, meta = _bound_client(request)
        body = await _json_body(request, allow_empty=True)
        expected = parse_if_match(request.headers.get("if-match"), required=False)
        if set(body) - {"reason"} or not isinstance(body.get("reason", ""), str):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Run controls only accept a reason")
        operation = f"execution.{verb}_run"
        digest = str(
            canonical_digest({"run_id": str(run_id), "action": verb, "body": body, "version": expected})
        )

        def _control() -> tuple[dict[str, Any], bool]:
            with app.uow_factory(meta, readonly=False) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.control")
                replay = _extract_idempotency_receipt(
                    uow,
                    workspace_id=run.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation=operation,
                    req_digest=digest,
                )
                if replay is not None:
                    return replay, True
                if expected is not None:
                    check_version(expected, run.row_version)
                action = {"pause": pause_run, "resume": resume_run, "cancel": cancel_run}[verb]
                updated = action(uow, run_id=run_id, now=app.clock.now())
                result = {
                    "run_id": str(run_id),
                    "status": _run_wire_status(updated.status),
                    "row_version": updated.row_version,
                }
                _save_idempotency_receipt(
                    uow,
                    app=app,
                    workspace_id=run.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation=operation,
                    req_digest=digest,
                    response_json=result,
                )
                uow.commit()
                return result, False

        result, replayed = await run_in_threadpool(_control)
        return JSONResponse(result, headers={"Idempotency-Replayed": "true"} if replayed else {})

    async def get_run(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                tasks = uow.repo(RunTaskRepository).list_for_run(run.id)
                return _run_to_view(uow, run, tasks), _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        headers = _cursor_headers_int(cursor, {"ETag": encode_etag(int(payload["row_version"]))})
        return JSONResponse(payload, status_code=200, headers=headers)

    async def get_run_tasks(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
                edges = uow.repo(RunTaskRepository).edges_for_run(run_id)
                open_reqs = uow.repo(InboxRepository).list_open_for_run(run_id)
                deps: dict[TaskId, list[str]] = {}
                for edge in edges:
                    deps.setdefault(edge.dependent_task_id, []).append(str(edge.prerequisite_task_id))
                return {
                    "tasks": [
                        _task_to_view(uow, t, open_requests=open_reqs, prerequisites=deps.get(t.id, ()))
                        for t in tasks
                    ],
                    "edges": [
                        {
                            "dependent_task_id": str(e.dependent_task_id),
                            "prerequisite_task_id": str(e.prerequisite_task_id),
                            "kind": e.kind.value,
                        }
                        for e in edges
                    ],
                }, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_run_budget(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                acct = uow.repo(BudgetRepository).get_for_run(run_id)
                accounts: list[dict[str, Any]] = []
                if acct is not None:
                    accounts.append(
                        {
                            "scope": "run",
                            "dimension": "tokens",
                            "limit": str(acct.max_tokens),
                            "spent": str(acct.used_tokens),
                        }
                    )
                return {"accounts": accounts, "unknown_usage_steps": 0}, _cursor_for_workspace(
                    uow, run.workspace_id
                )

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_run_history(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
                dec_repo = uow.repo(DecisionRecordRepository)
                entries: list[dict[str, Any]] = []
                seq = 0
                events = uow.repo(EventReader).after_workspace_seq(run.workspace_id, 0, types=None, limit=500)
                for ev in events:
                    if ev.stream_id != run_id and ev.payload.get("run_id") != str(run_id):
                        continue
                    seq += 1
                    ev_type = str(ev.type)
                    if ev_type == "TaskAdvanced" and ev.payload.get("action") == "rework":
                        ev_type = "urn:planner:execution:event:task-rework-required:v1"
                    entries.append(
                        {
                            "seq": seq,
                            "event_id": str(ev.id),
                            "event_type": ev_type,
                            "occurred_at": ev.occurred_at.isoformat(),
                            "recorded_at": ev.occurred_at.isoformat(),
                            "coverage": "complete",
                            "reason_codes": [],
                            "nodes": [],
                            "edges": [],
                        }
                    )
                for task in tasks:
                    for dec in dec_repo.list_for_task(task.id):
                        if dec.action == "rework" and not any(
                            e["event_type"] == "urn:planner:execution:event:task-rework-required:v1"
                            for e in entries
                        ):
                            seq += 1
                            entries.append(
                                {
                                    "seq": seq,
                                    "event_id": str(dec.id),
                                    "event_type": "urn:planner:execution:event:task-rework-required:v1",
                                    "occurred_at": dec.decided_at.isoformat(),
                                    "recorded_at": dec.decided_at.isoformat(),
                                    "coverage": "complete",
                                    "reason_codes": list(dec.reason_codes),
                                    "nodes": [],
                                    "edges": [],
                                }
                            )
                return {
                    "run_id": str(run.id),
                    "through_seq": seq,
                    "scanned_through_seq": seq,
                    "coverage": "complete",
                    "builder_version": 1,
                    "next_after": None,
                    "entries": entries,
                }, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_run_timeline(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                events = uow.repo(EventReader).after_workspace_seq(run.workspace_id, 0, types=None, limit=500)
                items: list[dict[str, Any]] = [
                    {
                        "seq": ev.workspace_seq or idx + 1,
                        "event_id": str(ev.id),
                        "event_type": str(ev.type),
                        "occurred_at": ev.occurred_at.isoformat(),
                        "payload": dict(ev.payload),
                    }
                    for idx, ev in enumerate(events)
                    if ev.stream_id == run_id or ev.payload.get("run_id") == str(run_id)
                ]
                return {"items": items, "next_after": None}, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_run_health(request: Request) -> Response:
        run_id = RunId(_uuid(request.path_params["run_id"], "run_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run = uow.repo(RunRepository).get(run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                return {
                    "run_id": str(run.id),
                    "status": _run_wire_status(run.status),
                    "emergency_stopped": run.emergency_stopped,
                }, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_task(request: Request) -> Response:
        task_id = TaskId(_uuid(request.path_params["task_id"], "task_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                task = uow.repo(RunTaskRepository).get(task_id)
                run = uow.repo(RunRepository).get(task.run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                open_reqs = uow.repo(InboxRepository).list_open_for_run(run.id)
                return _task_to_view(uow, task, open_requests=open_reqs), _cursor_for_workspace(
                    uow, run.workspace_id
                )

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_task_attempts(request: Request) -> Response:
        task_id = TaskId(_uuid(request.path_params["task_id"], "task_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                task = uow.repo(RunTaskRepository).get(task_id)
                run = uow.repo(RunRepository).get(task.run_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                view = _task_to_view(uow, task)
                return {"attempts": view["attempts"]}, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def get_attempt(request: Request) -> Response:
        attempt_id = AttemptId(_uuid(request.path_params["attempt_id"], "attempt_id"))
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                _task, run, view = _read_attempt_and_stages(uow, attempt_id)
                _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                return view, _cursor_for_workspace(uow, run.workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def stream_attempt_live(request: Request) -> Response:
        attempt_id = AttemptId(_uuid(request.path_params["attempt_id"], "attempt_id"))
        _client, basis, meta = _bound_client(request)
        raw_after = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
        after = _opt_int(raw_after, "after", minimum=0) or 0
        authorizer = RbacAuthorizer(app.clock)

        def _authorize_and_check_ended() -> bool:
            with app.uow_factory(meta, readonly=True, isolation=Isolation.REPEATABLE_READ) as uow:
                authorizer.admit_basis(uow, basis)
                attempt = uow.repo(AttemptRepository).get(attempt_id)
                run = uow.repo(RunRepository).get(attempt.run_id)
                scopes = uow.repo(ScopeRegistry)
                ws_scope = scopes.get(ScopeId(run.workspace_id))
                if ws_scope.kind is not ScopeKind.WORKSPACE or ws_scope.workspace_id != run.workspace_id:
                    raise NotFound(ErrorCode.NOT_FOUND, "Workspace not found")
                proj_scope = scopes.get(ScopeId(run.project_id))
                if proj_scope.kind is not ScopeKind.PROJECT or proj_scope.workspace_id != run.workspace_id:
                    raise NotFound(ErrorCode.NOT_FOUND, "Project not found")
                _require_scope_permission(uow, basis, proj_scope.id, "run.read")
                return attempt.state is not AttemptState.RUNNING

        already_ended = await run_in_threadpool(_authorize_and_check_ended)
        broker = get_attempt_live_broker(app)
        if already_ended:
            broker.mark_ended(attempt_id)

        async def _events() -> AsyncIterator[bytes]:
            stream = broker.subscribe(
                attempt_id,
                after=after,
                keepalive_seconds=_ATTEMPT_LIVE_RECHECK_SECONDS,
            )
            async with contextlib.aclosing(stream):
                async for frame in stream:
                    try:
                        await run_in_threadpool(_authorize_and_check_ended)
                    except PlannerError:
                        return
                    yield frame.encode("utf-8")

        return StreamingResponse(
            _events(),
            status_code=200,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    async def get_inbox(request: Request) -> Response:
        q = request.query_params
        scope_raw = (q.get("scope") or "").strip()
        kind_part, sep, id_part = scope_raw.partition(":")
        if not sep or kind_part not in {"project", "run"}:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid inbox scope {scope_raw!r}",
                details={"field": "scope"},
            )
        scope_uuid = _uuid(id_part, "scope")
        kinds_filter = {k for k in (q.get("kinds") or "").split(",") if k}
        states_filter = {s for s in (q.get("states") or "").split(",") if s}
        _client, basis, meta = _bound_client(request)

        def _load() -> tuple[dict[str, Any], int | None]:
            with app.uow_factory(meta, readonly=True) as uow:
                run_repo = uow.repo(RunRepository)
                task_repo = uow.repo(RunTaskRepository)
                if kind_part == "project":
                    _require_scope_permission(uow, basis, ScopeId(scope_uuid), "run.read")
                    workspace_id = uow.repo(ProjectRepository).get(ProjectId(scope_uuid)).workspace_id
                    runs = _list_project_runs_sync(uow, ProjectId(scope_uuid))
                else:
                    run = run_repo.get(RunId(scope_uuid))
                    _require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                    workspace_id = run.workspace_id
                    runs = [run]

                runs_by_id = {r.id: r for r in runs}
                reqs = _list_decision_requests_for_scope(uow, scope_kind=kind_part, scope_id=scope_uuid)
                items: list[dict[str, Any]] = []
                for req in reqs:
                    r_obj = runs_by_id.get(req.run_id) or run_repo.get(req.run_id)
                    t_obj = task_repo.get(req.task_id)
                    wire = _decision_request_wire(req, run=r_obj, task=t_obj)
                    if kinds_filter and wire["kind"] not in kinds_filter:
                        continue
                    if states_filter and wire["state"] not in states_filter:
                        continue
                    items.append(wire)

                rev_checks_cache: dict[RevisionId, dict[str, dict[str, Any]]] = {}
                for run in runs:
                    rev_checks: dict[str, dict[str, Any]] = {}
                    if run.revision_id is not None:
                        rev_checks = rev_checks_cache.setdefault(
                            run.revision_id, _revision_check_specs(uow, run.revision_id)
                        )
                    tasks = task_repo.list_for_run(run.id)
                    for manual_item in _pending_manual_checks_for_run(
                        uow, run=run, tasks=tasks, rev_checks=rev_checks
                    ):
                        if kinds_filter and "manual_check" not in kinds_filter:
                            continue
                        if states_filter and "open" not in states_filter:
                            continue
                        items.append(manual_item)

                return {"items": items, "next_after": None}, _cursor_for_workspace(uow, workspace_id)

        payload, cursor = await run_in_threadpool(_load)
        return JSONResponse(payload, status_code=200, headers=_cursor_headers_int(cursor))

    async def answer_decision(request: Request) -> Response:
        req_id = _uuid(request.path_params["request_id"], "request_id")
        body = await _json_body(request)
        raw_answer_obj = body.get("answer")
        if not isinstance(raw_answer_obj, Mapping):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "answer object is required",
                details={"field": "answer"},
            )
        answer_obj = cast("Mapping[str, Any]", raw_answer_obj)
        raw_answer_val = answer_obj.get("value")
        chosen = str(
            answer_obj.get("option_id")
            or answer_obj.get("text")
            or (json.dumps(raw_answer_val) if raw_answer_val is not None else "")
        ).strip()
        rationale = str(body.get("rationale") or "")
        expected_revision = body.get("expected_revision")
        _client, basis, meta = _bound_client(request)
        req_digest = canonical_digest({"request_id": str(req_id), **body})

        def _answer() -> dict[str, Any]:
            now = app.clock.now()
            with app.uow_factory(meta, readonly=False) as uow:
                inbox = uow.repo(InboxRepository)
                dr = inbox.get_request(req_id)
                _require_scope_permission(uow, basis, ScopeId(dr.project_id), "inbox.answer")
                replayed = _extract_idempotency_receipt(
                    uow,
                    workspace_id=dr.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.answer_decision_request",
                    req_digest=req_digest,
                )
                if replayed is not None:
                    return replayed
                if expected_revision is not None and dr.row_version != int(expected_revision):
                    raise Conflict(
                        ErrorCode.VERSION_CONFLICT,
                        "decision request version conflict",
                        details={"expected": expected_revision, "actual": dr.row_version},
                    )
                updated_req, ans = answer_decision_request(
                    uow,
                    request_id=req_id,
                    answered_by=basis.actor.principal_id,
                    chosen_option=chosen,
                    rationale=rationale,
                    ids=app.ids,
                    now=now,
                )
                res = {
                    "request_id": str(updated_req.id),
                    "answer_id": str(ans.id),
                    "status": updated_req.status.value,
                    "revision": updated_req.row_version,
                }
                _save_idempotency_receipt(
                    uow,
                    app=app,
                    workspace_id=dr.workspace_id,
                    basis=basis,
                    meta=meta,
                    operation="execution.answer_decision_request",
                    req_digest=req_digest,
                    response_json=res,
                )
                uow.commit()
                return res

        return JSONResponse(await run_in_threadpool(_answer), status_code=200)

    async def record_manual_verdict(request: Request) -> Response:
        check_exec_id = _uuid(request.path_params["check_execution_id"], "check_execution_id")
        body = await _json_body(request)
        verdict = str(body.get("verdict", "")).strip().lower()
        if verdict not in {"pass", "fail"}:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "verdict must be 'pass' or 'fail'")
        expected_revision = body.get("expected_revision")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "expected_revision must be a positive integer",
                details={"field": "expected_revision"},
            )
        raw_revision_id = body.get("revision_id")
        expected_revision_id = _uuid(raw_revision_id, "revision_id") if raw_revision_id is not None else None
        outcome = "passed" if verdict == "pass" else "failed"
        _client, basis, meta = _bound_client(request)
        authorizer = RbacAuthorizer(app.clock)

        def _apply() -> dict[str, Any]:
            now = app.clock.now()
            with app.uow_factory(meta, readonly=False) as uow:
                authorizer.admit_basis(uow, basis)
                target_task, target_check_key, target_spec = _find_pending_manual_check(uow, check_exec_id)
                manual_def = (
                    target_spec.definition if isinstance(target_spec.definition, ManualDefinition) else None
                )
                if manual_def is None:
                    raise NotFound(
                        ErrorCode.NOT_FOUND,
                        f"Pending manual check {check_exec_id} not found",
                        details={"check_execution_id": str(check_exec_id)},
                    )
                if verdict not in manual_def.allowed_verdicts:
                    raise ValidationFailed(
                        ErrorCode.SCHEMA_INVALID,
                        f"Verdict {verdict!r} is not allowed for manual check {target_check_key!r}",
                        details={"field": "verdict", "allowed_verdicts": list(manual_def.allowed_verdicts)},
                    )
                target_run = uow.repo(RunRepository).get(target_task.run_id)
                _require_scope_permission(uow, basis, ScopeId(target_run.project_id), "check.verdict")
                _require_resolver_role(
                    uow,
                    basis,
                    run=target_run,
                    required_role_name=manual_def.actor_role,
                    check_key=target_check_key,
                )
                if target_run.emergency_stopped or target_run.status is not RunStatus.RUNNING:
                    raise PreconditionFailed(
                        ErrorCode.RUN_NOT_ACTIVE,
                        f"Cannot record manual verdict on run with status {target_run.status.value}",
                        details={"run_id": str(target_run.id), "status": target_run.status.value},
                    )
                if expected_revision is not None and target_task.row_version != expected_revision:
                    raise Conflict(
                        ErrorCode.VERSION_CONFLICT,
                        "manual check version conflict",
                        details={"expected": expected_revision, "actual": target_task.row_version},
                    )
                if expected_revision_id is not None and target_task.revision_id != RevisionId(
                    expected_revision_id
                ):
                    raise Conflict(
                        ErrorCode.VERSION_CONFLICT,
                        "manual check does not belong to requested revision_id",
                        details={
                            "expected_revision_id": str(expected_revision_id),
                            "actual_revision_id": (
                                None if target_task.revision_id is None else str(target_task.revision_id)
                            ),
                        },
                    )
                uow.repo(CheckExecutionRepository).add(
                    CheckExecution(
                        id=check_exec_id,
                        workspace_id=target_task.workspace_id,
                        run_id=target_task.run_id,
                        task_id=target_task.id,
                        revision_id=target_task.revision_id,
                        check_spec_id=EntityId(target_spec.id),
                        check_key=target_check_key,
                        outcome=outcome,
                        recorded_at=now,
                    )
                )
                decision, _rec, updated_task = advance_task(
                    uow,
                    run_id=target_task.run_id,
                    task_id=target_task.id,
                    ids=app.ids,
                    now=now,
                )
                complete_run_if_terminal(
                    uow,
                    run_id=target_task.run_id,
                    actor_id=basis.actor.principal_id,
                    ids=app.ids,
                    now=now,
                )
                uow.commit()
                if (
                    target_task.current_attempt_id is not None
                    and updated_task.status in TERMINAL_TASK_STATUSES
                ):
                    get_attempt_live_broker(app).mark_ended(target_task.current_attempt_id)
                return {
                    "check_execution_id": str(check_exec_id),
                    "outcome": outcome,
                    "task_status": updated_task.status.value,
                    "decision_action": decision.action,
                }

        return JSONResponse(await run_in_threadpool(_apply), status_code=200)

    async def empty_policy_intents(request: Request) -> Response:
        _ = request_auth_basis(request)
        return JSONResponse({"items": [], "next": None}, status_code=200)

    return (
        AsgiRoute("/api/v1/auth/session", auth_session, methods=("GET",), name="web_auth_session"),
        AsgiRoute("/api/v1/me", whoami, methods=("GET",), name="web_me"),
        AsgiRoute("/api/v1/tokens", list_tokens, methods=("GET",), name="web_list_tokens"),
        AsgiRoute(
            "/api/v1/tokens/{token_id}/rotate",
            rotate_token,
            methods=("POST",),
            name="web_rotate_token",
        ),
        AsgiRoute("/api/v1/memberships", list_memberships, methods=("GET",), name="web_list_memberships"),
        AsgiRoute(
            "/api/v1/memberships/{scope_id}/{principal_id}",
            revoke_membership,
            methods=("DELETE",),
            name="web_revoke_membership",
        ),
        AsgiRoute(
            "/api/v1/principals/{principal_id}/disable",
            disable_principal,
            methods=("POST",),
            name="web_disable_principal",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/projects",
            list_workspace_projects,
            methods=("GET",),
            name="web_list_workspace_projects",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/projects",
            create_workspace_project,
            methods=("POST",),
            name="web_create_workspace_project",
        ),
        AsgiRoute("/api/v1/hosts", list_hosts, methods=("GET",), name="web_list_hosts"),
        AsgiRoute("/api/v1/hosts/{host_id}", get_host, methods=("GET",), name="web_get_host"),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/workers",
            list_workers,
            methods=("GET",),
            name="web_list_workers",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/workers",
            register_worker,
            methods=("POST",),
            name="web_register_worker",
        ),
        AsgiRoute(
            "/api/v1/workers/{worker_id}/state",
            set_worker_state,
            methods=("POST",),
            name="web_set_worker_state",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/repositories",
            list_workspace_repos,
            methods=("GET",),
            name="web_list_workspace_repos",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/repositories",
            list_project_repos,
            methods=("GET",),
            name="web_list_project_repos",
        ),
        # Settings
        AsgiRoute(
            "/api/v1/config/explain",
            config_explain,
            methods=("GET",),
            name="web_config_explain",
        ),
        AsgiRoute(
            "/api/v1/config/effective",
            config_effective,
            methods=("GET",),
            name="web_config_effective",
        ),
        AsgiRoute("/api/v1/config/schema", config_schema, methods=("GET",), name="web_config_schema"),
        AsgiRoute("/api/v1/config/entries", config_entries, methods=("GET",), name="web_config_entries"),
        AsgiRoute("/api/v1/config/export", config_export, methods=("GET",), name="web_config_export"),
        AsgiRoute("/api/v1/config/history", config_history, methods=("GET",), name="web_config_history"),
        AsgiRoute("/api/v1/config/import", config_import, methods=("POST",), name="web_config_import"),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}",
            config_set_entry,
            methods=("PUT",),
            name="web_config_set_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}",
            config_remove_entry,
            methods=("DELETE",),
            name="web_config_remove_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}/unset",
            config_unset_entry,
            methods=("POST",),
            name="web_config_unset_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}/lock",
            lambda r: config_lock_entry(r, lock=True),
            methods=("POST",),
            name="web_config_lock_entry",
        ),
        AsgiRoute(
            "/api/v1/config/entries/{scope}/{key}/unlock",
            lambda r: config_lock_entry(r, lock=False),
            methods=("POST",),
            name="web_config_unlock_entry",
        ),
        # Artifacts
        AsgiRoute("/api/v1/files", list_files, methods=("GET",), name="web_list_files"),
        AsgiRoute(
            "/api/v1/projects/{project_id}/files",
            add_project_file,
            methods=("POST",),
            name="web_add_project_file",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/files",
            add_workspace_file,
            methods=("POST",),
            name="web_add_workspace_file",
        ),
        AsgiRoute("/api/v1/files/{file_id}", get_file, methods=("GET",), name="web_get_file"),
        AsgiRoute(
            "/api/v1/files/{file_id}/versions",
            list_file_versions,
            methods=("GET",),
            name="web_list_file_versions",
        ),
        AsgiRoute(
            "/api/v1/files/{file_id}/versions",
            add_file_version,
            methods=("POST",),
            name="web_add_file_version",
        ),
        AsgiRoute(
            "/api/v1/file-versions/{file_version_id}",
            get_file_version,
            methods=("GET",),
            name="web_get_file_version",
        ),
        AsgiRoute(
            "/api/v1/file-versions/{file_version_id}/content",
            get_file_version_content,
            methods=("GET",),
            name="web_get_file_version_content",
        ),
        AsgiRoute(
            "/api/v1/files/{file_id}/trash",
            lambda r: trash_or_restore_file(r, trash=True),
            methods=("POST",),
            name="web_trash_file",
        ),
        AsgiRoute(
            "/api/v1/files/{file_id}/restore",
            lambda r: trash_or_restore_file(r, trash=False),
            methods=("POST",),
            name="web_restore_file",
        ),
        # Extensions
        AsgiRoute(
            "/api/v1/extensions/resources",
            list_extensions_resources,
            methods=("GET",),
            name="web_ext_resources",
        ),
        AsgiRoute(
            "/api/v1/extensions/resolve",
            resolve_extension_resource,
            methods=("GET",),
            name="web_ext_resolve",
        ),
        # Planning
        AsgiRoute(
            "/api/v1/projects/{project_id}/plans",
            list_project_plans,
            methods=("GET",),
            name="web_list_project_plans",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/plans",
            create_project_plan,
            methods=("POST",),
            name="web_create_project_plan",
        ),
        AsgiRoute("/api/v1/plans/resolve", resolve_plan, methods=("GET",), name="web_resolve_plan"),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts",
            list_plan_drafts,
            methods=("GET",),
            name="web_list_plan_drafts",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/changes",
            save_draft_changes,
            methods=("POST",),
            name="web_save_draft_changes",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/validate",
            validate_draft,
            methods=("POST",),
            name="web_validate_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/publication-preview",
            preview_publication,
            methods=("POST",),
            name="web_preview_publication",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/abandon",
            abandon_draft,
            methods=("POST",),
            name="web_abandon_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/publish",
            publish_draft,
            methods=("POST",),
            name="web_publish_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/rebase",
            rebase_draft,
            methods=("POST",),
            name="web_rebase_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/restore",
            restore_revision,
            methods=("POST",),
            name="web_restore_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions",
            list_revisions,
            methods=("GET",),
            name="web_list_revisions",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}",
            get_revision,
            methods=("GET",),
            name="web_get_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/diff",
            diff_source,
            methods=("GET",),
            name="web_diff_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/diff",
            diff_source,
            methods=("GET",),
            name="web_diff_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/stats",
            stats_source,
            methods=("GET",),
            name="web_stats_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/stats",
            stats_source,
            methods=("GET",),
            name="web_stats_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/ready-preview",
            ready_preview_source,
            methods=("GET",),
            name="web_ready_preview_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/ready-preview",
            ready_preview_source,
            methods=("GET",),
            name="web_ready_preview_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/export",
            export_source,
            methods=("GET",),
            name="web_export_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/export",
            export_source,
            methods=("GET",),
            name="web_export_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/simulate",
            simulate_source,
            methods=("GET",),
            name="web_simulate_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/simulate",
            simulate_source,
            methods=("GET",),
            name="web_simulate_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/entities/{ref}",
            get_entity_source,
            methods=("GET",),
            name="web_entity_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/entities/{ref}",
            get_entity_source,
            methods=("GET",),
            name="web_entity_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/entities",
            list_entities,
            methods=("GET",),
            name="web_list_entities",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/text",
            read_plan_text,
            methods=("GET",),
            name="web_read_plan_text",
        ),
        # Execution & Inbox
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/readiness",
            revision_readiness,
            methods=("POST",),
            name="web_revision_readiness",
        ),
        AsgiRoute("/api/v1/plans/{plan_id}/runs", start_plan_run, methods=("POST",), name="web_start_run"),
        AsgiRoute(
            "/api/v1/projects/{project_id}/runs",
            list_project_runs,
            methods=("GET",),
            name="web_list_project_runs",
        ),
        AsgiRoute(
            "/api/v1/execution/detail",
            execution_detail,
            methods=("GET",),
            name="web_execution_detail",
        ),
        AsgiRoute("/api/v1/runs/{run_id}/pause", control_run, methods=("POST",), name="web_pause_run"),
        AsgiRoute("/api/v1/runs/{run_id}/resume", control_run, methods=("POST",), name="web_resume_run"),
        AsgiRoute("/api/v1/runs/{run_id}/cancel", control_run, methods=("POST",), name="web_cancel_run"),
        AsgiRoute("/api/v1/runs/{run_id}", get_run, methods=("GET",), name="web_get_run"),
        AsgiRoute("/api/v1/runs/{run_id}/tasks", get_run_tasks, methods=("GET",), name="web_get_run_tasks"),
        AsgiRoute(
            "/api/v1/runs/{run_id}/budget",
            get_run_budget,
            methods=("GET",),
            name="web_get_run_budget",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/history",
            get_run_history,
            methods=("GET",),
            name="web_get_run_history",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/timeline",
            get_run_timeline,
            methods=("GET",),
            name="web_get_run_timeline",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/health",
            get_run_health,
            methods=("GET",),
            name="web_get_run_health",
        ),
        AsgiRoute("/api/v1/tasks/{task_id}", get_task, methods=("GET",), name="web_get_task"),
        AsgiRoute(
            "/api/v1/tasks/{task_id}/attempts",
            get_task_attempts,
            methods=("GET",),
            name="web_get_task_attempts",
        ),
        AsgiRoute("/api/v1/attempts/{attempt_id}", get_attempt, methods=("GET",), name="web_get_attempt"),
        AsgiRoute(
            "/api/v1/attempts/{attempt_id}/live",
            stream_attempt_live,
            methods=("GET",),
            name="web_stream_attempt_live",
        ),
        AsgiRoute("/api/v1/inbox", get_inbox, methods=("GET",), name="web_get_inbox"),
        AsgiRoute(
            "/api/v1/decision-requests/{request_id}/answer",
            answer_decision,
            methods=("POST",),
            name="web_answer_decision",
        ),
        AsgiRoute(
            "/api/v1/check-executions/{check_execution_id}/verdict",
            record_manual_verdict,
            methods=("POST",),
            name="web_record_manual_verdict",
        ),
        AsgiRoute(
            "/api/v1/policy/intents",
            empty_policy_intents,
            methods=("GET",),
            name="web_policy_intents",
        ),
    )
