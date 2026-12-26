"""Project-level hook endpoints (``evaluate`` callback for ``orch-local``, plus direct routes)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast
from uuid import UUID

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api._request import read_json_body
from planner.entrypoints.api.auth import request_auth_basis
from planner.entrypoints.api.middleware import BodyPolicy
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, ValidationFailed
from planner.kernel.ids import ProjectId, RunId, ScopeId
from planner.modules.access.public import RbacAuthorizer, effective_permissions
from planner.modules.execution.public import ReviewRepository, RunRepository, RunTaskRepository
from planner.modules.project_hooks.public import (
    HookMode,
    HookVerdict,
    ProjectHookDecision,
    check_plan_guard,
    check_review_gate,
    generate_run_report,
    render_session_context,
)
from planner.modules.workspace.public import ProjectRepository

__all__ = ["PROJECT_HOOK_BODY_POLICIES", "build_project_hook_routes"]

PROJECT_HOOK_BODY_POLICIES: tuple[BodyPolicy, ...] = (
    BodyPolicy("POST", "/api/v1/projects/{project_id}/hooks/evaluate", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/projects/{project_id}/hooks/plan-guard", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/hooks/review-gate", allow_empty_body=True),
)

_CANONICAL_SURFACE: Mapping[str, str] = {
    "lifecycle.plan_guard": "lifecycle.plan_guard",
    "plan_guard": "lifecycle.plan_guard",
    "lifecycle.review_gate": "lifecycle.review_gate",
    "review_gate": "lifecycle.review_gate",
    "context.session_start": "context.session_start",
    "session_start": "context.session_start",
    "session_context": "context.session_start",
    "lifecycle.run_report": "lifecycle.run_report",
    "run_report": "lifecycle.run_report",
}

_VALID_TARGETS = frozenset({"claude_code", "codex", "cursor", "gemini_cli", "grok"})


def _uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID string")
    try:
        return UUID(value)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID") from None


def _decision_json(decision: ProjectHookDecision) -> dict[str, Any]:
    return {
        "verdict": decision.verdict.value,
        "surface": decision.surface.value,
        "reason_code": decision.reason_code,
        "message": decision.message,
        "additional_context": decision.additional_context,
    }


def _truncate_chars(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    return text[:limit]


def _hook_decision_wire(
    *,
    surface: str,
    mode: HookMode,
    verdict: str,
    reason_code: str | None = None,
    user_message: str | None = None,
    agent_message: str | None = None,
    additional_context: str | None = None,
) -> dict[str, Any]:
    """Build a ``HookDecision`` strictly matching ``ai-core/schemas/v1/hook_decision.schema.json``."""
    return {
        "schema_version": "v1",
        "surface": surface[:64],
        "mode": mode.value,
        "verdict": verdict,
        "reason_code": _truncate_chars(reason_code, 64),
        "user_message": _truncate_chars(user_message, 1000),
        "agent_message": _truncate_chars(agent_message, 1000),
        "additional_context": _truncate_chars(additional_context, 8000),
    }


def _hook_mode(raw: object) -> HookMode:
    value = "strict" if raw is None else str(raw)
    try:
        return HookMode(value)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid hook mode {value!r}") from None


def _normalize_event_paths(event: Mapping[str, Any]) -> list[str]:
    cwd = str(event.get("cwd", "")).rstrip("/")
    collected: list[str] = []
    raw_paths = event.get("paths", [])
    if isinstance(raw_paths, list):
        collected.extend(
            item.strip() for item in cast("list[object]", raw_paths) if isinstance(item, str) and item.strip()
        )
    raw_ops = event.get("file_operations", [])
    if isinstance(raw_ops, list):
        for op in cast("list[object]", raw_ops):
            if isinstance(op, Mapping):
                p = cast("Mapping[str, Any]", op).get("path")
                if isinstance(p, str) and p.strip():
                    collected.append(p.strip())
    normalized: list[str] = []
    for raw in collected:
        if cwd and raw.startswith(cwd + "/"):
            normalized.append(raw[len(cwd) + 1 :])
        else:
            normalized.append(raw.lstrip("./") if raw.startswith("./") else raw)
    return normalized


def _evaluate_review_gate_surface(
    uow: Any,
    *,
    project_id: ProjectId,
    perms: frozenset[str],
    body: Mapping[str, Any],
    mode: HookMode,
) -> dict[str, Any]:
    if "run.read" not in perms:
        raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires run.read")
    runs = uow.repo(RunRepository).list_active_for_project(project_id)
    review_repo = uow.repo(ReviewRepository)
    task_repo = uow.repo(RunTaskRepository)
    raw_digest = body.get("current_tree_digest")
    if runs and isinstance(raw_digest, str) and raw_digest:
        dec = check_review_gate(uow, run_id=runs[0].id, current_tree_digest=raw_digest, mode=mode)
        return {
            "decision": _hook_decision_wire(
                surface="lifecycle.review_gate",
                mode=mode,
                verdict=dec.verdict.value,
                reason_code=dec.reason_code,
                user_message=dec.message,
                agent_message=dec.message,
                additional_context=dec.additional_context,
            ),
            "policy_context": None,
            "mode": mode.value,
        }

    any_review_required = False
    has_open_blockers = False
    all_fresh_green = True
    for run in runs:
        tasks = task_repo.list_for_run(run.id)
        run_needs_review = any(t.review_mode == "required" for t in tasks)
        if run_needs_review:
            any_review_required = True
        reviews = review_repo.list_for_run(run.id)
        if any(r.open_blockers > 0 for r in reviews):
            has_open_blockers = True
        if run_needs_review and not any(r.verdict.value == "green" and r.open_blockers == 0 for r in reviews):
            all_fresh_green = False

    if mode is HookMode.OFF or not any_review_required or (not has_open_blockers and all_fresh_green):
        verdict = HookVerdict.ALLOW.value
        reason_code: str | None = None
        msg: str | None = None
        review_fresh = True
    else:
        review_fresh = False
        reason_code = "REVIEW_BLOCKERS_OPEN" if has_open_blockers else "REVIEW_RECEIPT_STALE"
        msg = (
            "Active run has unresolved review blockers."
            if has_open_blockers
            else "Active run requires a fresh green review receipt."
        )
        verdict = HookVerdict.CONTEXT.value if mode is HookMode.WARN else HookVerdict.DENY.value
    return {
        "decision": _hook_decision_wire(
            surface="lifecycle.review_gate",
            mode=mode,
            verdict=verdict,
            reason_code=reason_code,
            user_message=msg,
            agent_message=msg,
            additional_context=msg if verdict == HookVerdict.CONTEXT.value else None,
        ),
        "policy_context": {"review_fresh": review_fresh, "open_blockers": has_open_blockers},
        "mode": mode.value,
    }


def _parse_evaluate_request(
    project_id: ProjectId, body: Mapping[str, Any]
) -> tuple[str, Mapping[str, Any], HookMode]:
    if body.get("schema_version") != "v1":
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "schema_version must be 'v1'", details={"field": "schema_version"}
        )
    body_project = body.get("project_id")
    if body_project is not None and _uuid(body_project, "project_id") != project_id:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Body project_id does not match URL project_id",
            details={"field": "project_id"},
        )
    target = body.get("target")
    if not isinstance(target, str) or target not in _VALID_TARGETS:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, f"Invalid hook target {target!r}", details={"field": "target"}
        )
    raw_surface = body.get("surface")
    if not isinstance(raw_surface, str) or raw_surface not in _CANONICAL_SURFACE:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported project hook surface {raw_surface!r}",
            details={"field": "surface"},
        )
    raw_event = body.get("event")
    if not isinstance(raw_event, Mapping):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "event must be a JSON object", details={"field": "event"}
        )
    return _CANONICAL_SURFACE[raw_surface], cast("Mapping[str, Any]", raw_event), _hook_mode(body.get("mode"))


async def _evaluate_project_hook(app: App, request: Request) -> Response:
    """``POST /api/v1/projects/{project_id}/hooks/evaluate`` for ``orch-local`` ``HttpPlannerCallback``."""
    project_id = ProjectId(_uuid(request.path_params.get("project_id"), "project_id"))
    body = await read_json_body(request, allow_empty=True)
    basis = request_auth_basis(request)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        surface, event, mode = _parse_evaluate_request(project_id, body)
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            perms = effective_permissions(uow, basis.actor, ScopeId(project_id))
            if "project.read" not in perms:
                raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires project.read")
            project = uow.repo(ProjectRepository).get(project_id)

            if surface == "lifecycle.plan_guard":
                dec = check_plan_guard(
                    uow,
                    project_id=project_id,
                    target_paths=_normalize_event_paths(event),
                    mode=mode,
                )
                return {
                    "decision": _hook_decision_wire(
                        surface=surface,
                        mode=mode,
                        verdict=dec.verdict.value,
                        reason_code=dec.reason_code,
                        user_message=dec.message,
                        agent_message=dec.message,
                        additional_context=dec.additional_context,
                    ),
                    "policy_context": None,
                    "mode": mode.value,
                }

            if surface == "lifecycle.review_gate":
                return _evaluate_review_gate_surface(
                    uow, project_id=project_id, perms=perms, body=body, mode=mode
                )

            if surface == "context.session_start":
                dec = render_session_context(uow, project_id=project_id, project_slug=project.slug.value)
                ctx_text = dec.additional_context or ""
                return {
                    "decision": _hook_decision_wire(
                        surface=surface,
                        mode=mode,
                        verdict=dec.verdict.value,
                        additional_context=ctx_text,
                    ),
                    "policy_context": {"session_context": ctx_text},
                    "mode": mode.value,
                }

            return {
                "decision": _hook_decision_wire(surface=surface, mode=mode, verdict=HookVerdict.NONE.value),
                "policy_context": None,
                "mode": mode.value,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _plan_guard(app: App, request: Request) -> Response:
    project_id = ProjectId(_uuid(request.path_params.get("project_id"), "project_id"))
    body = await read_json_body(request, allow_empty=True)
    basis = request_auth_basis(request)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        raw_paths: object = body.get("target_paths", [])
        if not isinstance(raw_paths, list) or not all(
            isinstance(p, str) for p in cast("list[object]", raw_paths)
        ):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "target_paths must be an array of strings")
        raw_managed: object = body.get("managed_paths", [])
        if not isinstance(raw_managed, list) or not all(
            isinstance(p, str) for p in cast("list[object]", raw_managed)
        ):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "managed_paths must be an array of strings")
        caller_run = body.get("caller_run_id")
        caller_run_id = RunId(_uuid(caller_run, "caller_run_id")) if caller_run is not None else None
        mode = _hook_mode(body.get("mode"))
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            if "project.read" not in effective_permissions(uow, basis.actor, ScopeId(project_id)):
                raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires project.read")
            return _decision_json(
                check_plan_guard(
                    uow,
                    project_id=project_id,
                    target_paths=cast("list[str]", raw_paths),
                    mode=mode,
                    caller_run_id=caller_run_id,
                    managed_paths=cast("list[str]", raw_managed),
                )
            )

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _review_gate(app: App, request: Request) -> Response:
    run_id = RunId(_uuid(request.path_params.get("run_id"), "run_id"))
    body = await read_json_body(request, allow_empty=True)
    basis = request_auth_basis(request)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        digest = body.get("current_tree_digest")
        if not isinstance(digest, str) or not digest:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "current_tree_digest is required")
        mode = _hook_mode(body.get("mode"))
        review_required = bool(body.get("review_required", True))
        expected_profile = cast("str | None", body.get("expected_profile"))
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            if "run.read" not in effective_permissions(uow, basis.actor, ScopeId(run.project_id)):
                raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires run.read")
            return _decision_json(
                check_review_gate(
                    uow,
                    run_id=run_id,
                    current_tree_digest=digest,
                    mode=mode,
                    review_required=review_required,
                    expected_profile=expected_profile,
                )
            )

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _session_context(app: App, request: Request) -> Response:
    project_id = ProjectId(_uuid(request.path_params.get("project_id"), "project_id"))
    basis = request_auth_basis(request)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            if "project.read" not in effective_permissions(uow, basis.actor, ScopeId(project_id)):
                raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires project.read")
            project = uow.repo(ProjectRepository).get(project_id)
            return _decision_json(
                render_session_context(uow, project_id=project_id, project_slug=project.slug.value)
            )

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


async def _run_report(app: App, request: Request) -> Response:
    run_id = RunId(_uuid(request.path_params.get("run_id"), "run_id"))
    basis = request_auth_basis(request)
    meta = request_meta(request)

    def _run() -> dict[str, Any]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            if "run.read" not in effective_permissions(uow, basis.actor, ScopeId(run.project_id)):
                raise Forbidden(ErrorCode.FORBIDDEN, "This operation requires run.read")
            report = generate_run_report(uow, run_id=run_id)
            return {
                "run_id": report.run_id,
                "kind": report.kind,
                "status": report.status,
                "spec_id": report.spec_id,
                "spec_digest": report.spec_digest,
                "task_counts": dict(report.task_counts),
                "accepted_tasks": report.accepted_tasks,
                "total_tasks": report.total_tasks,
                "review_count": report.review_count,
                "green_reviews": report.green_reviews,
                "open_blockers": report.open_blockers,
                "open_inbox_requests": report.open_inbox_requests,
                "plan_accepted": report.plan_accepted,
                "budget_used_tokens": report.budget_used_tokens,
                "budget_max_tokens": report.budget_max_tokens,
            }

    return JSONResponse(await run_in_threadpool(_run), status_code=200)


def build_project_hook_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Build project-scoped hook evaluation endpoints."""

    async def evaluate(req: Request) -> Response:
        return await _evaluate_project_hook(app, req)

    async def plan_guard(req: Request) -> Response:
        return await _plan_guard(app, req)

    async def review_gate(req: Request) -> Response:
        return await _review_gate(app, req)

    async def session_ctx(req: Request) -> Response:
        return await _session_context(app, req)

    async def run_rep(req: Request) -> Response:
        return await _run_report(app, req)

    return (
        AsgiRoute(
            "/api/v1/projects/{project_id}/hooks/evaluate",
            evaluate,
            methods=("POST",),
            name="project_hook_evaluate",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/hooks/plan-guard",
            plan_guard,
            methods=("POST",),
            name="project_hook_plan_guard",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/hooks/review-gate",
            review_gate,
            methods=("POST",),
            name="project_hook_review_gate",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/hooks/session-context",
            session_ctx,
            methods=("GET",),
            name="project_hook_session_context",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/hooks/run-report",
            run_rep,
            methods=("GET",),
            name="project_hook_run_report",
        ),
    )
