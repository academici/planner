"""Phase-A context manifest models, canonical digests, and draft assembly."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, cast

from ai_core.canonical import (  # pyright: ignore[reportMissingTypeStubs]
    canonical_json_digest as _ai_core_canonical_json_digest,
)

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.ids import (
    AttemptId,
    ContextManifestId,
    FileVersionId,
    PlanId,
    ProjectId,
    RevisionId,
    RunId,
    TaskId,
    WorkspaceId,
)

from .orch_bridge import estimate_tokens

__all__ = [
    "ASSEMBLER_VERSION",
    "ESTIMATOR_ID",
    "BlockType",
    "BudgetClass",
    "DraftBlockInput",
    "HostInputRequest",
    "ManifestState",
    "PhaseBSubmission",
    "StoredContextManifest",
    "build_phase_a_draft",
    "canonical_json_digest",
    "sha256_text",
]

ESTIMATOR_ID: Final = "heuristic-v1"
ASSEMBLER_VERSION: Final = 1


class ManifestState(StrEnum):
    DRAFT = "draft"
    FINAL = "final"


class BudgetClass(StrEnum):
    CORE = "core"
    TASK = "task"
    SUPPORTING = "supporting"
    RETRIEVAL = "retrieval"


class BlockType(StrEnum):
    RESUME_NOTE = "resume_note"
    SYSTEM_CONSTRAINTS = "system_constraints"
    ROLE_CONTRACT = "role_contract"
    RUN_RULES = "run_rules"
    RUNTIME_NOTES = "runtime_notes"
    TASK_CONTRACT = "task_contract"
    ACCEPTANCE = "acceptance"
    REQUIREMENTS = "requirements"
    DECISIONS = "decisions"
    DECISION_ANSWERS = "decision_answers"
    REVIEW_FEEDBACK = "review_feedback"
    PREVIOUS_ATTEMPT = "previous_attempt"
    CANDIDATE_DIFF = "candidate_diff"
    FINDINGS_UNDER_REVIEW = "findings_under_review"
    CONTEXT_MAP = "context_map"
    STEERING = "steering"
    SKILLS = "skills"
    SKILL_INDEX = "skill_index"
    MATERIALS = "materials"
    REPO_INSTRUCTIONS = "repo_instructions"
    RESEARCH = "research"
    MEMORY = "memory"
    HISTORY = "history"
    RESULT_CONTRACT = "result_contract"


def canonical_json_digest(payload: object) -> str:
    """Delegate canonical JSON v1 digest to ``ai_core.canonical.canonical_json_digest`` (ADR 0027)."""
    return _ai_core_canonical_json_digest(payload)


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class DraftBlockInput:
    """Server-owned Phase-A context block before Phase-B worker host-block collection."""

    block_type: BlockType
    budget_class: BudgetClass
    mandatory: bool
    source_kind: str
    source_ref: str
    source_version: str
    trust: str
    text: str
    atomic_group: str | None = None
    content_stored: bool = True
    research_query_ids: tuple[str, ...] = ()
    reason: str | None = None

    def resolved_reason(self) -> str:
        if self.reason is not None:
            cleaned = self.reason.strip()
            if not cleaned:
                raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "block reason must be non-empty")
            return cleaned
        return "mandatory" if self.mandatory else "optional_material"


@dataclass(frozen=True, slots=True)
class HostInputRequest:
    """Bounded host file request issued by Phase-A for Phase-B worker collection."""

    request_id: str
    kind: str
    mount: str
    path: str
    max_bytes: int = 4096
    required: bool = False
    block_type: BlockType = BlockType.MATERIALS
    trust: str = "repository"
    source_ref: str | None = None
    alternatives: tuple[str, ...] = ()
    follow_symlinks: bool = True
    skip_if_resolved_in: tuple[str, ...] = ()

    def to_wire(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "kind": self.kind,
            "mount": self.mount,
            "path": self.path,
            "alternatives": list(self.alternatives),
            "selector": {
                "kind": "whole",
                "sections": [],
                "heading": None,
                "line_from": None,
                "line_to": None,
            },
            "max_bytes": self.max_bytes,
            "required": self.required,
            "block_type": self.block_type.value,
            "trust": self.trust,
            "source_ref": self.source_ref or f"repo:{self.mount}/{self.path}",
            "follow_symlinks": self.follow_symlinks,
            "skip_if_resolved_in": list(self.skip_if_resolved_in),
            "research": None,
        }


@dataclass(frozen=True, slots=True)
class StoredContextManifest:
    """Server-persisted context manifest (Phase-A ``draft`` -> verified Phase-B ``final``)."""

    id: ContextManifestId
    workspace_id: WorkspaceId
    project_id: ProjectId
    plan_id: PlanId | None
    revision_id: RevisionId | None
    run_id: RunId | None
    task_id: TaskId | None
    attempt_id: AttemptId | None
    state: ManifestState
    draft_digest: str
    estimator_id: str
    assembler_version: int
    total_limit: int
    manifest_document: Mapping[str, Any]
    block_texts: Mapping[str, str] = field(default_factory=dict[str, str])
    host_rows: tuple[Mapping[str, Any], ...] = ()
    finalization_digest: str | None = None
    prompt_digest: str | None = None
    prompt_file_version_id: FileVersionId | None = None
    created_at: datetime | None = None
    finalized_at: datetime | None = None
    row_version: int = 1

    def __post_init__(self) -> None:
        if (self.plan_id is None) != (self.revision_id is None):
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "context manifest plan_id and revision_id must either both be set or both be null",
            )
        doc_copy = cast("dict[str, Any]", json.loads(json.dumps(dict(self.manifest_document))))
        disallowed_refs: set[str] = set()
        raw_blocks = doc_copy.get("blocks", ())
        if isinstance(raw_blocks, list):
            for entry_obj in cast("list[object]", raw_blocks):
                if isinstance(entry_obj, Mapping):
                    entry = cast("Mapping[str, Any]", entry_obj)
                    if entry.get("content_stored") is False:
                        ref = entry.get("block_ref")
                        if isinstance(ref, str):
                            disallowed_refs.add(ref)
        sanitized_texts = {
            str(k): str(v) for k, v in self.block_texts.items() if str(k) not in disallowed_refs
        }
        object.__setattr__(self, "manifest_document", doc_copy)
        object.__setattr__(self, "block_texts", sanitized_texts)


@dataclass(frozen=True, slots=True)
class PhaseBSubmission:
    """Worker-submitted Phase-B finalization proof verified via ``orch_native.verify_finalization``."""

    manifest_id: ContextManifestId
    draft_digest: str
    estimator_id: str
    host_meta: tuple[Mapping[str, Any], ...]
    facts_meta: Mapping[str, Any]
    claimed_selection: Mapping[str, Any]
    rendered_prompt_digest: str
    artifact_prompt_digest: str
    prompt_file_version_id: FileVersionId
    finalized_at: str
    expected_finalization_digest: str
    store_host_content: bool = False
    runtime_self_loaded: tuple[Mapping[str, Any], ...] = ()


def build_phase_a_draft(  # noqa: PLR0913 - explicit Phase-A draft parameters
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
    """Assemble an immutable Phase-A ``draft`` manifest using ``orch_native.estimate_tokens``."""
    if total_limit < 1:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "total_limit must be positive")
    wire_blocks: list[dict[str, Any]] = []
    block_texts: dict[str, str] = {}
    for ordinal, block in enumerate(blocks):
        ref = f"d:{ordinal}"
        tokens = estimate_tokens(block.text)
        digest = sha256_text(block.text)
        reason = block.resolved_reason()
        if block.content_stored:
            block_texts[ref] = block.text
        wire_blocks.append(
            {
                "ordinal": ordinal,
                "block_ref": ref,
                "position": None,
                "block_type": block.block_type.value,
                "budget_class": block.budget_class.value,
                "mandatory": block.mandatory,
                "source_kind": block.source_kind,
                "source_ref": block.source_ref,
                "source_version": block.source_version,
                "trust": block.trust,
                "tokens_estimate": tokens,
                "content_digest": digest,
                "included": None,
                "reason": reason,
                "detail": None,
                "atomic_group": block.atomic_group,
                "content_stored": block.content_stored,
                "research_query_ids": list(block.research_query_ids),
            }
        )

    wire_host_inputs = [req.to_wire() for req in host_inputs]
    budgets = {
        bc.value: {"tokens": None, "limit": class_limits.get(bc)}
        for bc in (BudgetClass.CORE, BudgetClass.TASK, BudgetClass.SUPPORTING, BudgetClass.RETRIEVAL)
    }
    trace = dict(skills_trace)
    skills_budget = int(trace.get("skills_budget", 0))
    non_explicit_skill_tokens = sum(
        int(b["tokens_estimate"])
        for b in wire_blocks
        if b["block_type"] == BlockType.SKILLS.value
        and b["reason"] not in {"explicit_plan", "explicit_profile"}
    )
    skills_remaining = int(trace.get("skills_remaining", max(0, skills_budget - non_explicit_skill_tokens)))
    repo_max_files = int(trace.get("repo_max_files", 8))
    resume_raw = trace.get("resume")
    resume_j: dict[str, Any] | None = (
        dict(cast("Mapping[str, Any]", resume_raw)) if isinstance(resume_raw, Mapping) else None
    )
    trace["skills_budget"] = skills_budget
    trace["skills_remaining"] = skills_remaining
    trace["repo_max_files"] = repo_max_files
    if resume_j is not None:
        trace["resume"] = resume_j

    d_blocks_meta = [
        {
            "block_ref": b["block_ref"],
            "ordinal": b["ordinal"],
            "block_type": b["block_type"],
            "budget_class": b["budget_class"],
            "mandatory": b["mandatory"],
            "source_kind": b["source_kind"],
            "source_ref": b["source_ref"],
            "source_version": b["source_version"],
            "trust": b["trust"],
            "atomic_group": b["atomic_group"],
            "tokens_estimate": b["tokens_estimate"],
            "content_digest": b["content_digest"],
            "reason": b["reason"],
        }
        for b in wire_blocks
        if b["block_ref"].startswith("d:")
    ]
    draft_meta: dict[str, Any] = {
        "manifest_id": str(manifest_id),
        "blocks": d_blocks_meta,
        "conditional": [],
        "host_inputs": wire_host_inputs,
        "budget": {
            "total_limit": total_limit,
            "class_limits": {
                "core": class_limits.get(BudgetClass.CORE),
                "retrieval": class_limits.get(BudgetClass.RETRIEVAL),
                "supporting": class_limits.get(BudgetClass.SUPPORTING),
                "task": class_limits.get(BudgetClass.TASK),
            },
            "skills_budget": skills_budget,
            "skills_remaining": skills_remaining,
            "estimator_id": ESTIMATOR_ID,
        },
        "repo_max_files": repo_max_files,
        "resume": resume_j,
    }
    draft_digest = canonical_json_digest(draft_meta)
    manifest_doc: dict[str, Any] = {
        "id": str(manifest_id),
        "state": ManifestState.DRAFT.value,
        "draft_digest": draft_digest,
        "mode": None,
        "task_digest": None,
        "prompt_digest": None,
        "prompt_file_version_id": None,
        "total_tokens_estimate": None,
        "total_limit": total_limit,
        "budgets": budgets,
        "blocks": wire_blocks,
        "host_facts": None,
        "skills_trace": trace,
        "diagnostics": [],
        "estimator_id": ESTIMATOR_ID,
        "assembler_version": ASSEMBLER_VERSION,
        "finalized_at": None,
        "host_inputs": wire_host_inputs,
        "runtime_self_loaded": [],
    }
    return StoredContextManifest(
        id=manifest_id,
        workspace_id=workspace_id,
        project_id=project_id,
        plan_id=plan_id,
        revision_id=revision_id,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        state=ManifestState.DRAFT,
        draft_digest=draft_digest,
        estimator_id=ESTIMATOR_ID,
        assembler_version=ASSEMBLER_VERSION,
        total_limit=total_limit,
        manifest_document=manifest_doc,
        block_texts=block_texts,
        created_at=created_at,
    )
