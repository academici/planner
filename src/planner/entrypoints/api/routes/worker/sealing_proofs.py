"""Output manifest validation, staged patch sealing, check binding, and review proofs."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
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
from planner.kernel.errors import Conflict, PreconditionFailed, ValidationFailed
from planner.kernel.ids import (
    AttemptId,
    FileVersionId,
    ProjectId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import RequestMeta, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.artifacts import public as artifacts
from planner.modules.context.public import (
    canonical_json_digest,
)
from planner.modules.execution.public import (
    TERMINAL_TASK_STATUSES,
    AssignmentRepository,
    AssignmentState,
    Attempt,
    AttemptRepository,
    AttemptStage,
    ExecutionBundleRepository,
    ReviewVerdict,
    RunRepository,
    RunStatus,
    RunTask,
    RunTaskRepository,
    StageState,
    thaw_json,
)
from planner.platform.config.store import ConfigStore, ScopeTree

from ._shared import (
    B64URL_RE,
    LOWER_HEX_RE,
    VALID_GIT_MODES,
    check_claim_binding,
    check_worker_uow_access,
    extract_claim,
    idempotency_lookup,
    idempotency_store,
    parse_uuid,
    worker_request_digest,
)
from .checks_review import (
    bind_worker_checks,
    resolve_run_checks_metadata,
    review_target,
    validate_plan_paths,
    validate_review,
)


def _encode_b64url_unpadded(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_and_validate_raw_path(b64: str) -> bytes:
    if not b64 or len(b64) % 4 == 1 or B64URL_RE.fullmatch(b64) is None:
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
    if len(oid) != oid_len or LOWER_HEX_RE.fullmatch(oid) is None:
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
    if not sep or mode not in VALID_GIT_MODES:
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
        raw_path = decode_and_validate_raw_path(path_b64)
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
            pairs.append((decode_and_validate_raw_path(raw_old), "absent"))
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


def extract_sealed_outputs(attempt: Attempt) -> list[dict[str, Any]]:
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


def extract_stage_output_refs(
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
        and parse_uuid(body_output_id, "output_id") != parse_uuid(payload_output_id, "output_id")
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Body output_id does not match outcome output_id",
            details={"field": "output_id"},
        )
    raw_output_id: object = body_output_id if body_output_id is not None else payload_output_id
    return output_digest, raw_output_id


def resolve_sealed_output_digest(attempt: Attempt, raw_output_id: object, stage_id: UUID) -> str:
    parsed_id = str(parse_uuid(raw_output_id, "output_id"))
    for entry in reversed(extract_sealed_outputs(attempt)):
        if entry.get("output_id") == parsed_id and entry.get("stage_record_id") == str(stage_id):
            digest = entry.get("manifest_digest")
            if isinstance(digest, str) and digest:
                return digest
    raise ValidationFailed(
        ErrorCode.INVALID_REFERENCE,
        "output_id does not match a sealed output for this attempt",
        details={"field": "output_id", "output_id": parsed_id},
    )


def preserve_sealed_outputs(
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


async def seal_output(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    require_worker_token(basis)
    assignment_id = parse_uuid(request.path_params.get("assignment_id"), "assignment_id")
    body = await read_json_body(request, allow_empty=True)
    parsed_claim = extract_claim(body, assignment_id)
    stage_record_id = parse_uuid(body.get("stage_record_id"), "stage_record_id")
    raw_step_id = body.get("step_id")
    step_id = parse_uuid(raw_step_id, "step_id") if raw_step_id is not None else None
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
        req_digest = worker_request_digest(
            "execution.seal_output", {"assignment_id": str(assignment_id), **body}
        )
        with app.uow_factory(meta, readonly=False) as uow:
            assign_repo = uow.repo(AssignmentRepository)
            assignment = assign_repo.get(assignment_id)
            check_worker_uow_access(
                app, uow, basis, workspace_id=assignment.workspace_id, worker_id=assignment.worker_id
            )
            check_claim_binding(parsed_claim, assignment)

            replayed = idempotency_lookup(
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
                validate_plan_paths(task, uow.repo(ExecutionBundleRepository).get(run.id), manifest_doc)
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
            sealed_outputs = extract_sealed_outputs(attempt)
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
            idempotency_store(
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


def _validate_worktree_flags(payload: dict[str, Any] | None, *, succeeded: bool) -> None:
    if payload is None:
        return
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


def _resolve_sealed_output_for_stage(
    *,
    stage: AttemptStage,
    task: RunTask,
    attempt: Attempt,
    succeeded: bool,
    output_digest: str | None,
    output_id: object,
) -> str | None:
    if output_id is not None:
        sealed = resolve_sealed_output_digest(attempt, output_id, stage.id)
        if output_digest is not None and output_digest != sealed:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "output_digest does not match sealed output_id",
                details={"field": "output_digest", "expected": sealed},
            )
        output_digest = sealed
    if (
        task.plan_id is not None
        and succeeded
        and stage.stage_type == "agent_step"
        and output_id is None
        and (
            task.work_kind in {"code", "docs", "config", "test"} or task.declared_write_scope or output_digest
        )
    ):
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Planned writer must seal its output first")
    return output_digest


def validate_stage_proof(  # noqa: PLR0913 -- explicit server-side proof validation
    uow: UnitOfWork,
    *,
    stage: AttemptStage,
    state: StageState,
    task: RunTask,
    attempt: Attempt,
    payload: dict[str, Any] | None,
    output_digest: str | None,
    output_id: object,
    outcome_kind: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, int | None]:
    """Resolve server-owned evidence before recording a worker outcome in the fenced transaction."""
    if payload is not None and ("sealed_outputs" in payload or "latest_output_id" in payload):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Reserved output metadata")
    succeeded = state is StageState.SUCCEEDED
    planned = task.plan_id is not None
    output_digest = _resolve_sealed_output_for_stage(
        stage=stage,
        task=task,
        attempt=attempt,
        succeeded=succeeded,
        output_digest=output_digest,
        output_id=output_id,
    )
    _validate_worktree_flags(payload, succeeded=succeeded)
    if stage.stage_type == "run_checks":
        if payload is not None and "checks" in payload:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "Client-supplied checks are forbidden on worker run_checks results",
                details={"field": "checks"},
            )
        if (payload and "results" in payload) or (planned and succeeded and task.checks):
            run = uow.repo(RunRepository).get(task.run_id)
            payload = bind_worker_checks(
                payload or {}, stage, resolve_run_checks_metadata(uow, run=run, task=task, stage=stage)
            )
    if planned and succeeded and stage.stage_type == "agent_review":
        allowed_review_outcomes = {"verdict_green", "verdict_attention", "verdict_red"}
        if outcome_kind not in allowed_review_outcomes:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                (
                    "Succeeded agent_review requires outcome_kind in "
                    "{verdict_green, verdict_attention, verdict_red}"
                ),
                details={"field": "outcome_kind"},
            )
        review_payload = payload or {}
        raw_verdict = review_payload.get("verdict")
        try:
            parsed_verdict = ReviewVerdict(str(raw_verdict))
        except ValueError:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid review verdict {raw_verdict!r}",
                details={"field": "verdict"},
            ) from None
        expected_verdict = outcome_kind.removeprefix("verdict_")
        if parsed_verdict.value != expected_verdict:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"Review verdict {parsed_verdict.value!r} does not match outcome_kind {outcome_kind!r}",
                details={"field": "verdict"},
            )
        target = review_target(uow, task)
        return review_payload, target.digest, validate_review(review_payload, target)
    if stage.stage_type in {"phase_gate", "acceptance_gate", "plan_acceptance"}:
        if output_digest is not None:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Gate cannot replace candidate")
        if succeeded and (payload or {}).get("accepted") is not True:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Gate requires explicit acceptance")
    return payload, output_digest, None
