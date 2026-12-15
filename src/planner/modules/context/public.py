"""Public facade of the context module."""

from __future__ import annotations

from .application import (
    assemble_context_draft,
    explain_context,
    finalize_context_manifest,
    get_context_manifest,
)
from .application.schemas import load_context_schemas
from .domain import (
    ASSEMBLER_VERSION,
    ESTIMATOR_ID,
    BlockType,
    BudgetClass,
    DraftBlockInput,
    HostInputRequest,
    ManifestState,
    PhaseBSubmission,
    StoredContextManifest,
    VerifiedFinalizationResult,
    build_phase_a_draft,
    canonical_json_digest,
    estimate_tokens,
    sha256_text,
    verify_finalization,
    verify_finalization_raw,
)
from .ports import ContextManifestRepository

__all__ = [
    "ASSEMBLER_VERSION",
    "ESTIMATOR_ID",
    "BlockType",
    "BudgetClass",
    "ContextManifestRepository",
    "DraftBlockInput",
    "HostInputRequest",
    "ManifestState",
    "PhaseBSubmission",
    "StoredContextManifest",
    "VerifiedFinalizationResult",
    "assemble_context_draft",
    "build_phase_a_draft",
    "canonical_json_digest",
    "estimate_tokens",
    "explain_context",
    "finalize_context_manifest",
    "get_context_manifest",
    "load_context_schemas",
    "sha256_text",
    "verify_finalization",
    "verify_finalization_raw",
]
