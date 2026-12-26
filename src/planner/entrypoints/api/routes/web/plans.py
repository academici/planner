"""Plan, draft, revision, diff, simulation, and readiness web routes."""

from __future__ import annotations

from functools import partial
from typing import Any, Literal, cast

from planner.application_bus.ports import IdempotencyReceipt, IdempotencyStore
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    JSONResponse,
    Request,
    Response,
    run_in_threadpool,
)
from planner.entrypoints.api.etag import parse_if_match
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    NotFound,
    PlannerError,
)
from planner.kernel.ids import (
    PlanId,
    RevisionId,
    ScopeId,
)
from planner.kernel.scopes import ScopeRef, ScopeRegistry
from planner.modules.access.public import RbacAuthorizer
from planner.modules.execution.public import (
    canonical_digest,
)
from planner.modules.planning.generated.commands import (
    AbandonDraft,
    CreatePlan,
    RebaseDraft,
    RestoreRevision,
    SaveDraft,
)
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
from planner.modules.planning.public import (
    DesignState,
    PlanRepository,
    RevisionRepository,
    calibration_findings,
    compile_execution_graph,
    compile_revision_to_execution_spec,
    from_document,
    resolve_calibration,
    specification_doc_from_json,
    validate_published_revision,
)
from planner.platform.config.store import ConfigStore, ScopeTree

from ._selection import (
    parse_execution_inputs,
    resolve_selected_tasks,
)
from ._shared import (
    READINESS_OPERATION,
    READINESS_TTL,
    ask_response,
    bound_client,
    dispatch_response,
    json_body,
    opt_bool,
    opt_int,
    parse_uuid,
    require_scope_permission,
)

__all__ = ["build_plan_routes"]


async def _list_project_plans(request: Request) -> Response:
    q = request.query_params
    dto = ListPlans(
        project_id=parse_uuid(request.path_params["project_id"], "project_id"),
        state=cast("Any", q.get("state") or "active"),
        purpose=cast("Any", q.get("purpose") or "standard"),
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _create_project_plan(request: Request) -> Response:
    body = await json_body(request)
    dto = CreatePlan.from_json({**body, "project_id": request.path_params["project_id"]})
    return await dispatch_response(request, dto, status_code=201, etag_from="row_version")


async def _resolve_plan(request: Request) -> Response:
    q = request.query_params
    dto = ResolvePlanRef(
        project_id=parse_uuid(q.get("project_id"), "project_id"),
        ref=str(q.get("ref", "")),
        follow_supersedes=opt_bool(q.get("follow_supersedes"), True),
    )
    return await ask_response(request, dto)


async def _list_plan_drafts(request: Request) -> Response:
    q = request.query_params
    dto = ListDrafts(
        plan_id=parse_uuid(request.path_params["plan_id"], "plan_id"),
        state=cast("Any", q.get("state") or "open"),
    )
    return await ask_response(request, dto)


async def _save_draft_changes(request: Request) -> Response:
    body = await json_body(request)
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
    return await dispatch_response(request, dto, etag_from="edit_version")


async def _validate_draft(request: Request) -> Response:
    body = await json_body(request, allow_empty=True)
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
    return await ask_response(request, dto)


async def _preview_publication(request: Request) -> Response:
    body = await json_body(request, allow_empty=True)
    version = body.get("expected_edit_version") or parse_if_match(
        request.headers.get("if-match"), required=True
    )
    dto = PreviewPublication(
        plan_id=parse_uuid(request.path_params["plan_id"], "plan_id"),
        draft_id=parse_uuid(request.path_params["draft_id"], "draft_id"),
        expected_edit_version=int(cast("Any", version)),
    )
    return await ask_response(request, dto)


async def _abandon_draft(request: Request) -> Response:
    body = await json_body(request, allow_empty=True)
    version = body.get("expected_edit_version") or parse_if_match(
        request.headers.get("if-match"), required=True
    )
    dto = AbandonDraft(
        plan_id=parse_uuid(request.path_params["plan_id"], "plan_id"),
        draft_id=parse_uuid(request.path_params["draft_id"], "draft_id"),
        expected_edit_version=int(cast("Any", version)),
    )
    return await dispatch_response(request, dto)


async def _rebase_draft(request: Request) -> Response:
    body = await json_body(request, allow_empty=True)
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
    return await dispatch_response(request, dto, etag_from="edit_version")


async def _restore_revision(request: Request) -> Response:
    body = await json_body(request)
    dto = RestoreRevision.from_json({**body, "plan_id": request.path_params["plan_id"]})
    return await dispatch_response(request, dto)


async def _list_revisions(request: Request) -> Response:
    q = request.query_params
    dto = ListRevisions(
        plan_id=parse_uuid(request.path_params["plan_id"], "plan_id"),
        before=opt_int(q.get("before"), "before", minimum=1),
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _get_revision(request: Request) -> Response:
    q = request.query_params
    include = q.get("include") or ""
    dto = GetRevision(
        plan_id=parse_uuid(request.path_params["plan_id"], "plan_id"),
        revision_id=parse_uuid(request.path_params["revision_id"], "revision_id"),
        include_document=True,
        include_tree=(include == "tree") or opt_bool(q.get("include_tree"), False),
    )
    return await ask_response(request, dto)


def _source_params(request: Request) -> dict[str, Any]:
    q = request.query_params
    rev = request.path_params.get("revision_id") or q.get("revision_id")
    draft = request.path_params.get("draft_id") or q.get("draft_id")
    ver = opt_int(q.get("expected_edit_version"), "expected_edit_version", minimum=1)
    out: dict[str, Any] = {"plan_id": request.path_params["plan_id"]}
    if rev is not None:
        out["revision_id"] = rev
    if draft is not None:
        out["draft_id"] = draft
    if ver is not None:
        out["expected_edit_version"] = ver
    return out


async def _diff_source(request: Request) -> Response:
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
    return await ask_response(request, dto)


async def _stats_source(request: Request) -> Response:
    return await ask_response(request, PlanStats.from_json(_source_params(request)))


async def _ready_preview_source(request: Request) -> Response:
    q = request.query_params
    params = _source_params(request)
    assume_done = q.getlist("assume_done")
    assume_granted = q.getlist("assume_granted")
    if assume_done:
        params["assume_done"] = assume_done
    if assume_granted:
        params["assume_granted"] = assume_granted
    if q.get("limit"):
        params["limit"] = opt_int(q.get("limit"), "limit", minimum=1)
    return await ask_response(request, ReadyPreview.from_json(params))


async def _export_source(request: Request) -> Response:
    return await ask_response(request, ExportSpecification.from_json(_source_params(request)))


async def _simulate_source(request: Request) -> Response:
    params = _source_params(request)
    tps = opt_int(request.query_params.get("tokens_per_second"), "tokens_per_second", minimum=1)
    if tps is not None:
        params["tokens_per_second"] = tps
    return await ask_response(request, Simulate.from_json(params))


async def _get_entity_source(request: Request) -> Response:
    params = _source_params(request)
    params["ref"] = request.path_params["ref"]
    return await ask_response(request, GetEntity.from_json(params))


async def _list_entities(request: Request) -> Response:
    q = request.query_params
    params = _source_params(request)
    kinds_raw = q.get("kinds")
    if kinds_raw:
        params["kinds"] = [k for k in kinds_raw.split(",") if k]
    after_raw = q.get("after")
    if after_raw:
        params["after"] = after_raw
    if q.get("limit"):
        params["limit"] = opt_int(q.get("limit"), "limit", minimum=1)
    return await ask_response(request, ListEntities.from_json(params))


async def _read_plan_text(request: Request) -> Response:
    q = request.query_params
    params = _source_params(request)
    params["target"] = q.get("target") or ""
    params["pointer"] = q.get("pointer") or ""
    if q.get("offset_bytes") is not None:
        params["offset_bytes"] = opt_int(q.get("offset_bytes"), "offset_bytes", minimum=0) or 0
    if q.get("max_bytes") is not None:
        params["max_bytes"] = opt_int(q.get("max_bytes"), "max_bytes", minimum=1) or 4096
    return await ask_response(request, ReadText.from_json(params))


# --- Execution & Inbox ---


async def _revision_readiness(app: App, request: Request) -> Response:
    plan_id = PlanId(parse_uuid(request.path_params["plan_id"], "plan_id"))
    revision_id = RevisionId(parse_uuid(request.path_params["revision_id"], "revision_id"))
    body = await json_body(request, allow_empty=True)
    inputs = parse_execution_inputs(body)
    _client, basis, meta = bound_client(request)

    def _check() -> dict[str, Any]:
        now = app.clock.now()
        with app.uow_factory(meta, readonly=False) as uow:
            RbacAuthorizer(app.clock).admit_basis(uow, basis)
            plan = uow.repo(PlanRepository).get(plan_id)
            require_scope_permission(uow, basis, ScopeId(plan.project_id), "plan.read")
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
                compiled = compile_revision_to_execution_spec(spec_model, rev_meta, calibration=calibration)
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
                selected_keys, sel_findings = resolve_selected_tasks(
                    compiled,
                    task_phase_by_key=task_phase_by_key,
                    valid_phases=valid_phases,
                    inputs=inputs,
                )
                findings_json.extend(sel_findings)
                findings_json.extend(calibration_findings(graph, selected_keys, calibration, spec_model))
                selected_phases = {task_phase_by_key[k] for k in selected_keys if k in task_phase_by_key}
                skeleton_phases = {p.key for p in spec_model.phases if p.design_state is DesignState.SKELETON}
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
                            "message": (f"phase {pkey} is a skeleton; execution readiness refuses its tasks"),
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
                    operation=READINESS_OPERATION,
                    key=str(report_id),
                    request_digest=inputs_digest,
                    result={"status": status, "selected_task_keys": list(selected_keys)},
                    created_at=now,
                    expires_at=now + READINESS_TTL,
                )
            )
            uow.commit()
            return {
                "report_id": str(report_id),
                "expires_at": (now + READINESS_TTL).isoformat(),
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


def build_plan_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct plan, draft, revision, diff, simulation, and readiness routes."""
    return (
        AsgiRoute(
            "/api/v1/projects/{project_id}/plans",
            _list_project_plans,
            methods=("GET",),
            name="web_list_project_plans",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/plans",
            _create_project_plan,
            methods=("POST",),
            name="web_create_project_plan",
        ),
        AsgiRoute("/api/v1/plans/resolve", _resolve_plan, methods=("GET",), name="web_resolve_plan"),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts",
            _list_plan_drafts,
            methods=("GET",),
            name="web_list_plan_drafts",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/changes",
            _save_draft_changes,
            methods=("POST",),
            name="web_save_draft_changes",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/validate",
            _validate_draft,
            methods=("POST",),
            name="web_validate_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/publication-preview",
            _preview_publication,
            methods=("POST",),
            name="web_preview_publication",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/abandon",
            _abandon_draft,
            methods=("POST",),
            name="web_abandon_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/rebase",
            _rebase_draft,
            methods=("POST",),
            name="web_rebase_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/restore",
            _restore_revision,
            methods=("POST",),
            name="web_restore_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions",
            _list_revisions,
            methods=("GET",),
            name="web_list_revisions",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}",
            _get_revision,
            methods=("GET",),
            name="web_get_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/diff",
            _diff_source,
            methods=("GET",),
            name="web_diff_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/diff",
            _diff_source,
            methods=("GET",),
            name="web_diff_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/stats",
            _stats_source,
            methods=("GET",),
            name="web_stats_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/stats",
            _stats_source,
            methods=("GET",),
            name="web_stats_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/ready-preview",
            _ready_preview_source,
            methods=("GET",),
            name="web_ready_preview_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/ready-preview",
            _ready_preview_source,
            methods=("GET",),
            name="web_ready_preview_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/export",
            _export_source,
            methods=("GET",),
            name="web_export_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/export",
            _export_source,
            methods=("GET",),
            name="web_export_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/simulate",
            _simulate_source,
            methods=("GET",),
            name="web_simulate_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/simulate",
            _simulate_source,
            methods=("GET",),
            name="web_simulate_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/entities/{ref}",
            _get_entity_source,
            methods=("GET",),
            name="web_entity_revision",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/drafts/{draft_id}/entities/{ref}",
            _get_entity_source,
            methods=("GET",),
            name="web_entity_draft",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/entities",
            _list_entities,
            methods=("GET",),
            name="web_list_entities",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/text",
            _read_plan_text,
            methods=("GET",),
            name="web_read_plan_text",
        ),
        AsgiRoute(
            "/api/v1/plans/{plan_id}/revisions/{revision_id}/readiness",
            partial(_revision_readiness, app),
            methods=("POST",),
            name="web_revision_readiness",
        ),
    )
