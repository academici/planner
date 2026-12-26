"""Inbox decision request and manual check verdict web routes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import partial
from typing import Any, cast

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    JSONResponse,
    Request,
    Response,
    run_in_threadpool,
)
from planner.entrypoints.api.live_attempts import get_attempt_live_broker
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    NotFound,
    PreconditionFailed,
    ValidationFailed,
)
from planner.kernel.ids import (
    EntityId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
)
from planner.modules.access.public import RbacAuthorizer
from planner.modules.execution.public import (
    TERMINAL_TASK_STATUSES,
    CheckExecution,
    CheckExecutionRepository,
    InboxRepository,
    RunRepository,
    RunStatus,
    RunTaskRepository,
    advance_task,
    answer_decision_request,
    canonical_digest,
    complete_run_if_terminal,
)
from planner.modules.planning.public import ManualDefinition
from planner.modules.workspace.public import ProjectRepository

from ._run_views import (
    decision_request_wire,
    find_pending_manual_check,
    pending_manual_checks_for_run,
    require_resolver_role,
    revision_check_specs,
)
from ._shared import (
    bound_client,
    cursor_for_workspace,
    cursor_headers_int,
    extract_idempotency_receipt,
    json_body,
    list_decision_requests_for_scope,
    list_project_runs_sync,
    parse_uuid,
    require_scope_permission,
    save_idempotency_receipt,
)

__all__ = ["build_inbox_verdict_routes"]


async def _get_inbox(app: App, request: Request) -> Response:
    q = request.query_params
    scope_raw = (q.get("scope") or "").strip()
    kind_part, sep, id_part = scope_raw.partition(":")
    if not sep or kind_part not in {"project", "run"}:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid inbox scope {scope_raw!r}",
            details={"field": "scope"},
        )
    scope_uuid = parse_uuid(id_part, "scope")
    kinds_filter = {k for k in (q.get("kinds") or "").split(",") if k}
    states_filter = {s for s in (q.get("states") or "").split(",") if s}
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run_repo = uow.repo(RunRepository)
            task_repo = uow.repo(RunTaskRepository)
            if kind_part == "project":
                require_scope_permission(uow, basis, ScopeId(scope_uuid), "run.read")
                workspace_id = uow.repo(ProjectRepository).get(ProjectId(scope_uuid)).workspace_id
                runs = list_project_runs_sync(uow, ProjectId(scope_uuid))
            else:
                run = run_repo.get(RunId(scope_uuid))
                require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
                workspace_id = run.workspace_id
                runs = [run]

            runs_by_id = {r.id: r for r in runs}
            reqs = list_decision_requests_for_scope(uow, scope_kind=kind_part, scope_id=scope_uuid)
            items: list[dict[str, Any]] = []
            for req in reqs:
                r_obj = runs_by_id.get(req.run_id) or run_repo.get(req.run_id)
                t_obj = task_repo.get(req.task_id)
                wire = decision_request_wire(req, run=r_obj, task=t_obj)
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
                        run.revision_id, revision_check_specs(uow, run.revision_id)
                    )
                tasks = task_repo.list_for_run(run.id)
                for manual_item in pending_manual_checks_for_run(
                    uow, run=run, tasks=tasks, rev_checks=rev_checks
                ):
                    if kinds_filter and "manual_check" not in kinds_filter:
                        continue
                    if states_filter and "open" not in states_filter:
                        continue
                    items.append(manual_item)

            return {"items": items, "next_after": None}, cursor_for_workspace(uow, workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _answer_decision(app: App, request: Request) -> Response:
    req_id = parse_uuid(request.path_params["request_id"], "request_id")
    body = await json_body(request)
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
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "expected_revision must be a positive integer",
            details={"field": "expected_revision"},
        )
    _client, basis, meta = bound_client(request)
    req_digest = canonical_digest({"request_id": str(req_id), **body})

    def _answer() -> dict[str, Any]:
        now = app.clock.now()
        with app.uow_factory(meta, readonly=False) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            inbox = uow.repo(InboxRepository)
            dr = inbox.get_request(req_id)
            require_scope_permission(uow, basis, ScopeId(dr.project_id), "inbox.answer")
            replayed = extract_idempotency_receipt(
                uow,
                workspace_id=dr.workspace_id,
                basis=basis,
                meta=meta,
                operation="execution.answer_decision_request",
                req_digest=req_digest,
            )
            if replayed is not None:
                return replayed
            if expected_revision is not None and dr.row_version != expected_revision:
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
            save_idempotency_receipt(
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


async def _record_manual_verdict(app: App, request: Request) -> Response:
    check_exec_id = parse_uuid(request.path_params["check_execution_id"], "check_execution_id")
    body = await json_body(request)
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
    expected_revision_id = parse_uuid(raw_revision_id, "revision_id") if raw_revision_id is not None else None
    outcome = "passed" if verdict == "pass" else "failed"
    _client, basis, meta = bound_client(request)
    authorizer = RbacAuthorizer(app.clock)

    def _apply() -> dict[str, Any]:
        now = app.clock.now()
        with app.uow_factory(meta, readonly=False) as uow:
            authorizer.admit_basis(uow, basis)
            target_task, target_check_key, target_spec = find_pending_manual_check(uow, check_exec_id)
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
            require_scope_permission(uow, basis, ScopeId(target_run.project_id), "check.verdict")
            require_resolver_role(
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
            if target_task.current_attempt_id is not None and updated_task.status in TERMINAL_TASK_STATUSES:
                get_attempt_live_broker(app).mark_ended(target_task.current_attempt_id)
            return {
                "check_execution_id": str(check_exec_id),
                "outcome": outcome,
                "task_status": updated_task.status.value,
                "decision_action": decision.action,
            }

    return JSONResponse(await run_in_threadpool(_apply), status_code=200)


def build_inbox_verdict_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct inbox decision request and manual check verdict routes."""
    return (
        AsgiRoute("/api/v1/inbox", partial(_get_inbox, app), methods=("GET",), name="web_get_inbox"),
        AsgiRoute(
            "/api/v1/decision-requests/{request_id}/answer",
            partial(_answer_decision, app),
            methods=("POST",),
            name="web_answer_decision",
        ),
        AsgiRoute(
            "/api/v1/check-executions/{check_execution_id}/verdict",
            partial(_record_manual_verdict, app),
            methods=("POST",),
            name="web_record_manual_verdict",
        ),
    )
