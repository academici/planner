"""Project-level hook endpoints (plan_guard, review_gate, session_context, run_report)."""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api.auth import request_auth_basis
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Forbidden, ValidationFailed
from planner.kernel.ids import ProjectId, RunId, ScopeId
from planner.modules.access.public import RbacAuthorizer, effective_permissions
from planner.modules.execution.public import RunRepository
from planner.modules.project_hooks.public import (
    HookMode,
    ProjectHookDecision,
    check_plan_guard,
    check_review_gate,
    generate_run_report,
    render_session_context,
)
from planner.modules.workspace.ports import ProjectRepository

__all__ = ["build_project_hook_routes"]


def _uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{field} must be a UUID string")
    try:
        return UUID(value)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid {field} UUID") from None


def _json_body(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid JSON body") from None
    if not isinstance(parsed, dict):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Body must be a JSON object")
    return cast("dict[str, Any]", parsed)


def _decision_json(decision: ProjectHookDecision) -> dict[str, Any]:
    return {
        "verdict": decision.verdict.value,
        "surface": decision.surface.value,
        "reason_code": decision.reason_code,
        "message": decision.message,
        "additional_context": decision.additional_context,
    }


def _hook_mode(raw: object) -> HookMode:
    value = "strict" if raw is None else str(raw)
    try:
        return HookMode(value)
    except ValueError:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"Invalid hook mode {value!r}") from None


async def _plan_guard(app: App, request: Request) -> Response:
    project_id = ProjectId(_uuid(request.path_params.get("project_id"), "project_id"))
    body = _json_body(await request.body())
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
    body = _json_body(await request.body())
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
