"""Run lifecycle, task, attempt, budget, timeline, and live SSE web routes."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from functools import partial
from typing import Any, cast

from planner.application_bus.ports import EventReader, IdempotencyStore
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    JSONResponse,
    Request,
    Response,
    StreamingResponse,
    run_in_threadpool,
)
from planner.entrypoints.api.etag import check_version, encode_etag, parse_if_match
from planner.entrypoints.api.live_attempts import get_attempt_live_broker
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    NotFound,
    PlannerError,
    PreconditionFailed,
    ValidationFailed,
    error_for,
)
from planner.kernel.events import EventEnvelope
from planner.kernel.ids import (
    AttemptId,
    PlanId,
    ProjectId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    WorkspaceId,
)
from planner.kernel.ports_uow import Isolation, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef, ScopeRegistry
from planner.modules.access.public import (
    RbacAuthorizer,
)
from planner.modules.execution.public import (
    AttemptRepository,
    AttemptState,
    BudgetRepository,
    DecisionRecordRepository,
    InboxRepository,
    RunRepository,
    RunTaskRepository,
    cancel_run,
    canonical_digest,
    pause_run,
    resume_run,
    schedule_ready_tasks,
    start_planned_run,
)
from planner.modules.planning.public import (
    PlanRepository,
    RequiredReview,
    RevisionRepository,
    compile_execution_graph,
    compile_revision_to_execution_spec,
    from_document,
    resolve_calibration,
    review_caps,
    specification_doc_from_json,
)
from planner.modules.workspace.public import ProjectRepository

from ._run_views import (
    read_attempt_and_stages,
    run_to_view,
    task_to_view,
)
from ._selection import (
    parse_execution_inputs,
    subset_execution_spec,
)
from ._shared import (
    ATTEMPT_LIVE_RECHECK_SECONDS,
    READINESS_OPERATION,
    bound_client,
    cursor_for_workspace,
    cursor_headers_int,
    extract_idempotency_receipt,
    json_body,
    list_project_runs_sync,
    opt_int,
    opt_uuid,
    parse_uuid,
    read_config_entries_map,
    require_scope_permission,
    run_wire_status,
    save_idempotency_receipt,
)

__all__ = ["build_run_routes"]

_RUN_EVENTS_PAGE_SIZE = 500
_RUN_EVENTS_MAX_PAGES = 20
_MAX_ATTEMPT_LIVE_STREAMS_PER_TOKEN = 8
_ACTIVE_ATTEMPT_STREAMS: dict[tuple[str, Any], int] = {}


def _list_run_workspace_events(
    uow: UnitOfWork,
    workspace_id: WorkspaceId,
    run_id: RunId,
) -> list[EventEnvelope]:
    reader = uow.repo(EventReader)
    after = 0
    matched: list[EventEnvelope] = []
    for _ in range(_RUN_EVENTS_MAX_PAGES):
        batch = reader.after_workspace_seq(workspace_id, after, types=None, limit=_RUN_EVENTS_PAGE_SIZE)
        if not batch:
            break
        matched.extend(
            ev for ev in batch if ev.stream_id == run_id or ev.payload.get("run_id") == str(run_id)
        )
        last_seq = batch[-1].workspace_seq
        if last_seq is None or last_seq <= after or len(batch) < _RUN_EVENTS_PAGE_SIZE:
            break
        after = last_seq
    return matched


async def _start_plan_run(app: App, request: Request) -> Response:
    plan_id = PlanId(parse_uuid(request.path_params["plan_id"], "plan_id"))
    body = await json_body(request)
    revision_id = RevisionId(parse_uuid(body.get("revision_id"), "revision_id"))
    raw_report_id = body.get("readiness_report_id")
    if raw_report_id is None:
        raise PreconditionFailed(
            ErrorCode.READINESS_REQUIRED,
            "readiness_report_id is required to start a planned run",
            details={"field": "readiness_report_id"},
        )
    readiness_report_id = parse_uuid(raw_report_id, "readiness_report_id")
    inputs = parse_execution_inputs(body)
    _client, basis, meta = bound_client(request)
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
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            plan = uow.repo(PlanRepository).get(plan_id)
            require_scope_permission(uow, basis, ScopeId(plan.project_id), "run.start")
            replayed = extract_idempotency_receipt(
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
                READINESS_OPERATION,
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
            filtered_spec = subset_execution_spec(compiled, selected_set)
            try:
                record = uow.repo(ScopeRegistry).ancestors(ScopeId(plan.id))[-1]
                scope = ScopeRef(record.kind, record.id)
            except NotFound:
                scope = ScopeRef(ScopeKind.PROJECT, ScopeId(plan.project_id))
            cfg = read_config_entries_map(app, uow, scope=scope)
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
                "status": run_wire_status(run.status),
                "task_count": len(tasks),
                "ready_task_ids": [str(tid) for tid in ready_ids],
                "bundle_digest": str(bundle.spec_digest),
                "calibration": calibration.snapshot(),
                "acceptance_scope": bundle.config_snapshot["planner.acceptance_scope"],
                "selected_task_keys": list(selected_keys),
                "queued": True,
            }
            save_idempotency_receipt(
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


async def _list_project_runs(app: App, request: Request) -> Response:
    project_id = ProjectId(parse_uuid(request.path_params["project_id"], "project_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            require_scope_permission(uow, basis, ScopeId(project_id), "run.read")
            project = uow.repo(ProjectRepository).get(project_id)
            runs = list_project_runs_sync(uow, project_id)
            task_repo = uow.repo(RunTaskRepository)
            items = [run_to_view(uow, r, task_repo.list_for_run(r.id)) for r in runs]
            return {"items": items, "next": None}, cursor_for_workspace(uow, project.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _execution_detail(app: App, request: Request) -> Response:
    q = request.query_params
    raw_run = opt_uuid(q.get("run_id"), "run_id")
    raw_task = opt_uuid(q.get("task_id"), "task_id")
    raw_attempt = opt_uuid(q.get("attempt_id"), "attempt_id")
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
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
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            return {
                "run_id": str(run.id),
                "workspace_id": str(run.workspace_id),
                "project_id": str(run.project_id),
                "plan_id": None if run.plan_id is None else str(run.plan_id),
                "revision_id": None if run.revision_id is None else str(run.revision_id),
                "row_version": run.row_version,
            }, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _control_run(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    verb = str(request.scope["path"]).rstrip("/").rsplit("/", 1)[-1]
    _client, basis, meta = bound_client(request)
    body = await json_body(request, allow_empty=True)
    expected = parse_if_match(request.headers.get("if-match"), required=False)
    if set(body) - {"reason"} or not isinstance(body.get("reason", ""), str):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Run controls only accept a reason")
    operation = f"execution.{verb}_run"
    digest = str(canonical_digest({"run_id": str(run_id), "action": verb, "body": body, "version": expected}))

    def _control() -> tuple[dict[str, Any], bool]:
        with app.uow_factory(meta, readonly=False) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.control")
            replay = extract_idempotency_receipt(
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
                "status": run_wire_status(updated.status),
                "row_version": updated.row_version,
            }
            save_idempotency_receipt(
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


async def _get_run(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            tasks = uow.repo(RunTaskRepository).list_for_run(run.id)
            return run_to_view(uow, run, tasks), cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    headers = cursor_headers_int(cursor, {"ETag": encode_etag(int(payload["row_version"]))})
    return JSONResponse(payload, status_code=200, headers=headers)


async def _get_run_tasks(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
            edges = uow.repo(RunTaskRepository).edges_for_run(run_id)
            open_reqs = uow.repo(InboxRepository).list_open_for_run(run_id)
            deps: dict[TaskId, list[str]] = {}
            for edge in edges:
                deps.setdefault(edge.dependent_task_id, []).append(str(edge.prerequisite_task_id))
            return {
                "tasks": [
                    task_to_view(uow, t, open_requests=open_reqs, prerequisites=deps.get(t.id, ()))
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
            }, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_run_budget(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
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
            return {"accounts": accounts, "unknown_usage_steps": 0}, cursor_for_workspace(
                uow, run.workspace_id
            )

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_run_history(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            tasks = uow.repo(RunTaskRepository).list_for_run(run_id)
            dec_repo = uow.repo(DecisionRecordRepository)
            entries: list[dict[str, Any]] = []
            seq = 0
            events = _list_run_workspace_events(uow, run.workspace_id, run_id)
            for ev in events:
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
            }, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_run_timeline(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            events = _list_run_workspace_events(uow, run.workspace_id, run_id)
            items: list[dict[str, Any]] = [
                {
                    "seq": ev.workspace_seq or idx + 1,
                    "event_id": str(ev.id),
                    "event_type": str(ev.type),
                    "occurred_at": ev.occurred_at.isoformat(),
                    "payload": cast("dict[str, Any]", app.redactor.document(dict(ev.payload))),
                }
                for idx, ev in enumerate(events)
            ]
            return {"items": items, "next_after": None}, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_run_health(app: App, request: Request) -> Response:
    run_id = RunId(parse_uuid(request.path_params["run_id"], "run_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            run = uow.repo(RunRepository).get(run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            return {
                "run_id": str(run.id),
                "status": run_wire_status(run.status),
                "emergency_stopped": run.emergency_stopped,
            }, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_task(app: App, request: Request) -> Response:
    task_id = TaskId(parse_uuid(request.path_params["task_id"], "task_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            task = uow.repo(RunTaskRepository).get(task_id)
            run = uow.repo(RunRepository).get(task.run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            open_reqs = uow.repo(InboxRepository).list_open_for_run(run.id)
            return task_to_view(uow, task, open_requests=open_reqs), cursor_for_workspace(
                uow, run.workspace_id
            )

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_task_attempts(app: App, request: Request) -> Response:
    task_id = TaskId(parse_uuid(request.path_params["task_id"], "task_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            task = uow.repo(RunTaskRepository).get(task_id)
            run = uow.repo(RunRepository).get(task.run_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            view = task_to_view(uow, task)
            return {"attempts": view["attempts"]}, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _get_attempt(app: App, request: Request) -> Response:
    attempt_id = AttemptId(parse_uuid(request.path_params["attempt_id"], "attempt_id"))
    _client, basis, meta = bound_client(request)

    def _load() -> tuple[dict[str, Any], int | None]:
        with app.uow_factory(meta, readonly=True) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            _task, run, view = read_attempt_and_stages(uow, attempt_id)
            require_scope_permission(uow, basis, ScopeId(run.project_id), "run.read")
            return view, cursor_for_workspace(uow, run.workspace_id)

    payload, cursor = await run_in_threadpool(_load)
    return JSONResponse(payload, status_code=200, headers=cursor_headers_int(cursor))


async def _stream_attempt_live(app: App, request: Request) -> Response:
    attempt_id = AttemptId(parse_uuid(request.path_params["attempt_id"], "attempt_id"))
    _client, basis, meta = bound_client(request)
    raw_after = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
    after = opt_int(raw_after, "after", minimum=0) or 0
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
            require_scope_permission(uow, basis, proj_scope.id, "run.read")
            return attempt.state is not AttemptState.RUNNING

    already_ended = await run_in_threadpool(_authorize_and_check_ended)
    quota_key = basis.stream_quota_key
    active_count = _ACTIVE_ATTEMPT_STREAMS.get(quota_key, 0)
    if active_count >= _MAX_ATTEMPT_LIVE_STREAMS_PER_TOKEN:
        raise error_for(ErrorCode.TOO_MANY_STREAMS, "Too many active attempt live streams")
    _ACTIVE_ATTEMPT_STREAMS[quota_key] = active_count + 1
    broker = get_attempt_live_broker(app)
    if already_ended:
        broker.mark_ended(attempt_id)

    async def _events() -> AsyncIterator[bytes]:
        stream = broker.subscribe(
            attempt_id,
            after=after,
            keepalive_seconds=ATTEMPT_LIVE_RECHECK_SECONDS,
        )
        try:
            async with contextlib.aclosing(stream):
                async for frame in stream:
                    try:
                        await run_in_threadpool(_authorize_and_check_ended)
                    except PlannerError:
                        return
                    safe_frame = app.redactor.text(frame)
                    yield safe_frame.encode("utf-8")
        finally:
            remaining = _ACTIVE_ATTEMPT_STREAMS.get(quota_key, 1) - 1
            if remaining <= 0:
                _ACTIVE_ATTEMPT_STREAMS.pop(quota_key, None)
            else:
                _ACTIVE_ATTEMPT_STREAMS[quota_key] = remaining

    return StreamingResponse(
        _events(),
        status_code=200,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def build_run_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct run lifecycle, task, attempt, budget, timeline, and live SSE routes."""
    return (
        AsgiRoute(
            "/api/v1/plans/{plan_id}/runs",
            partial(_start_plan_run, app),
            methods=("POST",),
            name="web_start_run",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/runs",
            partial(_list_project_runs, app),
            methods=("GET",),
            name="web_list_project_runs",
        ),
        AsgiRoute(
            "/api/v1/execution/detail",
            partial(_execution_detail, app),
            methods=("GET",),
            name="web_execution_detail",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/pause", partial(_control_run, app), methods=("POST",), name="web_pause_run"
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/resume",
            partial(_control_run, app),
            methods=("POST",),
            name="web_resume_run",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/cancel",
            partial(_control_run, app),
            methods=("POST",),
            name="web_cancel_run",
        ),
        AsgiRoute("/api/v1/runs/{run_id}", partial(_get_run, app), methods=("GET",), name="web_get_run"),
        AsgiRoute(
            "/api/v1/runs/{run_id}/tasks",
            partial(_get_run_tasks, app),
            methods=("GET",),
            name="web_get_run_tasks",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/budget",
            partial(_get_run_budget, app),
            methods=("GET",),
            name="web_get_run_budget",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/history",
            partial(_get_run_history, app),
            methods=("GET",),
            name="web_get_run_history",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/timeline",
            partial(_get_run_timeline, app),
            methods=("GET",),
            name="web_get_run_timeline",
        ),
        AsgiRoute(
            "/api/v1/runs/{run_id}/health",
            partial(_get_run_health, app),
            methods=("GET",),
            name="web_get_run_health",
        ),
        AsgiRoute("/api/v1/tasks/{task_id}", partial(_get_task, app), methods=("GET",), name="web_get_task"),
        AsgiRoute(
            "/api/v1/tasks/{task_id}/attempts",
            partial(_get_task_attempts, app),
            methods=("GET",),
            name="web_get_task_attempts",
        ),
        AsgiRoute(
            "/api/v1/attempts/{attempt_id}",
            partial(_get_attempt, app),
            methods=("GET",),
            name="web_get_attempt",
        ),
        AsgiRoute(
            "/api/v1/attempts/{attempt_id}/live",
            partial(_stream_attempt_live, app),
            methods=("GET",),
            name="web_stream_attempt_live",
        ),
    )
