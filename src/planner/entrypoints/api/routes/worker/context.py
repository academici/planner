"""Phase-A/B context draft assembly, step preparation, and manifest finalization."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from planner.application_bus.context import AuthBasis
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api._request import read_json_body
from planner.entrypoints.api.auth import request_auth_basis, require_worker_token
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict, Forbidden, PreconditionFailed, ValidationFailed
from planner.kernel.ids import (
    ContextManifestId,
    FileVersionId,
    ScopeId,
)
from planner.kernel.ports_uow import RequestMeta, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.access.public import (
    TokenPepperSource,
    TokenSecret,
    issue_assignment_token,
    revoke_assignment_tokens,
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
    Assignment,
    AssignmentLease,
    AssignmentRepository,
    AssignmentState,
    AttemptStage,
    ExecutionBundle,
    Run,
    RunTask,
    finalize_stage_context,
    thaw_json,
)
from planner.platform.config.store import ConfigStore, ScopeTree

from ._shared import (
    DEFAULT_ASSIGNMENT_PERMISSIONS,
    DEFAULT_CONTEXT_TOTAL_LIMIT,
    DEFAULT_HOST_MAX_BYTES,
    DEFAULT_HOST_MAX_WORK_PATHS,
    V1_HOST_STATUS,
    ParsedClaim,
    check_claim_binding,
    check_worker_uow_access,
    extract_claim,
    parse_uuid,
    positive_config_int,
    resolve_agent_role,
)
from .checks_review import review_target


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
                "status": V1_HOST_STATUS.get(raw_status, raw_status),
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


def prepare_agent_stage_step(  # noqa: PLR0913 -- explicit pinned step preparation inputs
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
    role = resolve_agent_role(stage.stage_type, stage_def)
    profile_name = (
        task.review_profile if stage.stage_type == "agent_review" and task.review_profile else task.profile
    )
    config_snapshot = thaw_json(bundle.config_snapshot)
    total_limit = positive_config_int(
        config_snapshot, "context.total_limit", default=DEFAULT_CONTEXT_TOTAL_LIMIT
    )
    max_bytes = positive_config_int(
        config_snapshot, "context.host_inputs.max_bytes", default=DEFAULT_HOST_MAX_BYTES
    )
    max_work_paths = positive_config_int(
        config_snapshot, "context.work_paths.max", default=DEFAULT_HOST_MAX_WORK_PATHS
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
        permissions=DEFAULT_ASSIGNMENT_PERMISSIONS,
        pepper=app.gateways.get(TokenPepperSource).pepper(),
        now=now,
    )

    contract = _build_task_contract_text(bundle, task, stage.stage_type)
    if stage.stage_type == "agent_review" and task.plan_id is not None:
        target = review_target(uow, task)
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
) -> tuple[StoredContextManifest, ParsedClaim | None, UUID | None]:
    existing = get_context_manifest(uow, manifest_id)
    raw_claim = body.get("claim")
    if isinstance(raw_claim, Mapping):
        claim_map = cast("Mapping[str, Any]", raw_claim)
        claim_assign_id = parse_uuid(claim_map.get("assignment_id"), "claim.assignment_id")
        parsed_claim = extract_claim(body, claim_assign_id)
        assign_repo = uow.repo(AssignmentRepository)
        assignment = assign_repo.get(claim_assign_id)
        check_worker_uow_access(
            app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
        )
        check_claim_binding(parsed_claim, assignment)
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
        if existing.attempt_id is not None:
            raise Conflict(
                ErrorCode.LEASE_LOST,
                "context manifest bound to an attempt requires a fenced claim",
                details={"manifest_id": str(manifest_id)},
            )
        claim_assign_id = None
        parsed_claim = None
        grant = basis.actor.grant
        if grant is None or grant.worker_id is None:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "Worker token bound to a worker_id is required to finalize context",
                details={"manifest_id": str(manifest_id)},
            )
        check_worker_uow_access(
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
        prompt_file_version_id = FileVersionId(parse_uuid(raw_pfv, "prompt_file_version_id"))
        version = uow.repo(artifacts.FileVersionRepository).get(prompt_file_version_id)
        file_rec = uow.repo(artifacts.FileRepository).get(version.file_id)
        if file_rec.workspace_id != existing.workspace_id or file_rec.project_id != existing.project_id:
            raise Forbidden(
                ErrorCode.FORBIDDEN,
                "prompt_file_version_id does not belong to the manifest workspace/project",
                details={"field": "prompt_file_version_id"},
            )
        version_view = artifacts.get_file_version(uow, prompt_file_version_id)
        if rendered_prompt_digest and version_view.digest != rendered_prompt_digest:
            raise ValidationFailed(
                ErrorCode.BLOB_DIGEST_MISMATCH,
                "prompt_file_version_id digest differs from rendered_prompt_digest",
                details={
                    "reason": "digest",
                    "expected": rendered_prompt_digest,
                    "actual": version_view.digest,
                },
            )
        artifact_prompt_digest = str(body.get("artifact_prompt_digest") or version_view.digest)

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


async def finalize_manifest(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    meta = request_meta(request)
    if meta.idempotency_key is not None:
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Idempotency-Key is forbidden on finalize-manifest",
            details={"field": "Idempotency-Key", "reason": "not_idempotent"},
        )
    manifest_id = ContextManifestId(parse_uuid(request.path_params.get("manifest_id"), "manifest_id"))
    body = await read_json_body(request, allow_empty=True)
    if "manifest_id" in body and parse_uuid(body.get("manifest_id"), "manifest_id") != manifest_id:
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
