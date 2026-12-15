"""Application services of the context module (Phase-A draft assembly & Phase-C orch-py verification)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed
from planner.kernel.ids import (
    AttemptId,
    ContextManifestId,
    PlanId,
    ProjectId,
    RevisionId,
    RunId,
    TaskId,
    WorkspaceId,
)
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.context.domain.events import ContextDraftAssembled, ContextManifestFinalized
from planner.modules.context.domain.manifest import (
    BudgetClass,
    DraftBlockInput,
    HostInputRequest,
    ManifestState,
    PhaseBSubmission,
    StoredContextManifest,
    build_phase_a_draft,
)
from planner.modules.context.domain.orch_bridge import (
    VerifiedFinalizationResult,
    verify_finalization,
)
from planner.modules.context.ports import ContextManifestRepository

__all__ = [
    "assemble_context_draft",
    "explain_context",
    "finalize_context_manifest",
    "get_context_manifest",
]


def assemble_context_draft(  # noqa: PLR0913 - explicit Phase-A draft inputs
    uow: UnitOfWork,
    *,
    manifest_id: ContextManifestId,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    blocks: Sequence[DraftBlockInput],
    host_inputs: Sequence[HostInputRequest] = (),
    total_limit: int = 50_000,
    class_limits: Mapping[BudgetClass, int | None] = {},
    skills_trace: Mapping[str, Any] = {},
    plan_id: PlanId | None = None,
    revision_id: RevisionId | None = None,
    run_id: RunId | None = None,
    task_id: TaskId | None = None,
    attempt_id: AttemptId | None = None,
    created_at: datetime | None = None,
) -> StoredContextManifest:
    """Assemble and store a Phase-A draft manifest (using ``orch_native.estimate_tokens``)."""
    manifest = build_phase_a_draft(
        manifest_id=manifest_id,
        workspace_id=workspace_id,
        project_id=project_id,
        blocks=blocks,
        host_inputs=host_inputs,
        total_limit=total_limit,
        class_limits=class_limits,
        skills_trace=skills_trace,
        plan_id=plan_id,
        revision_id=revision_id,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        created_at=created_at,
    )
    uow.repo(ContextManifestRepository).add(manifest)
    uow.record(
        ContextDraftAssembled(
            manifest_id=manifest.id,
            workspace_id=workspace_id,
            project_id=project_id,
            draft_digest=manifest.draft_digest,
            estimator_id=manifest.estimator_id,
        )
    )
    return manifest


def finalize_context_manifest(
    uow: UnitOfWork,
    submission: PhaseBSubmission,
    *,
    now: datetime,
) -> tuple[StoredContextManifest, VerifiedFinalizationResult]:
    """Verify a Phase-B finalization submission strictly via ``orch_native.verify_finalization``."""
    repo = uow.repo(ContextManifestRepository)
    stored = repo.get(submission.manifest_id)
    if stored.state is ManifestState.FINAL:
        raise PreconditionFailed(
            ErrorCode.CONTEXT_CONFLICT,
            "context manifest is already finalized",
            details={"manifest_id": str(stored.id)},
        )

    wire_request: dict[str, Any] = {
        "stored_draft": dict(stored.manifest_document),
        "draft_digest": submission.draft_digest,
        "estimator_id": submission.estimator_id,
        "host_meta": [dict(row) for row in submission.host_meta],
        "facts_meta": dict(submission.facts_meta),
        "claimed_selection": dict(submission.claimed_selection),
        "rendered_prompt_digest": submission.rendered_prompt_digest,
        "artifact_prompt_digest": submission.artifact_prompt_digest,
        "prompt_file_version_id": str(submission.prompt_file_version_id),
        "finalized_at": submission.finalized_at,
        "store_host_content": submission.store_host_content,
        "runtime_self_loaded": [dict(item) for item in submission.runtime_self_loaded],
        "expected_finalization_digest": submission.expected_finalization_digest,
    }
    verified = verify_finalization(wire_request)

    finalized = replace(
        stored,
        state=ManifestState.FINAL,
        manifest_document=verified.manifest,
        host_rows=verified.host_rows,
        finalization_digest=verified.finalization_digest,
        prompt_digest=submission.rendered_prompt_digest,
        prompt_file_version_id=submission.prompt_file_version_id,
        finalized_at=now,
        row_version=stored.row_version + 1,
    )
    repo.save_finalized(finalized, expected_version=stored.row_version)
    uow.record(
        ContextManifestFinalized(
            manifest_id=finalized.id,
            workspace_id=finalized.workspace_id,
            project_id=finalized.project_id,
            finalization_digest=verified.finalization_digest,
            prompt_digest=submission.rendered_prompt_digest,
        )
    )
    return finalized, verified


def get_context_manifest(uow: UnitOfWork, manifest_id: ContextManifestId) -> StoredContextManifest:
    return uow.repo(ContextManifestRepository).get(manifest_id)


def explain_context(uow: UnitOfWork, manifest_id: ContextManifestId) -> dict[str, Any]:
    """Return a structured summary of a context manifest without leaking secrets."""
    manifest = uow.repo(ContextManifestRepository).get(manifest_id)
    doc = manifest.manifest_document
    return {
        "manifest_id": str(manifest.id),
        "state": manifest.state.value,
        "draft_digest": manifest.draft_digest,
        "finalization_digest": manifest.finalization_digest,
        "estimator_id": manifest.estimator_id,
        "assembler_version": manifest.assembler_version,
        "total_limit": manifest.total_limit,
        "total_tokens_estimate": doc.get("total_tokens_estimate"),
        "block_count": len(doc.get("blocks", ())),
        "host_row_count": len(manifest.host_rows),
        "prompt_digest": manifest.prompt_digest,
    }
