"""Worker check binding, review target resolution, and plan path validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid5

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed, ValidationFailed
from planner.kernel.path_globs import covers
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.execution.public import (
    AttemptRepository,
    AttemptStage,
    ExecutionBundle,
    Run,
    RunTask,
    RunTaskRepository,
    StageState,
    TaskStatus,
    canonical_digest,
)
from planner.modules.planning.public import RevisionRepository


def resolve_run_checks_metadata(
    uow: UnitOfWork,
    *,
    run: Run,
    task: RunTask,
    stage: AttemptStage | None = None,
) -> list[dict[str, Any]]:
    """Return check specifications from the plan revision matching ``task.checks``."""
    if not task.checks or run.revision_id is None:
        return []
    rev_doc = uow.repo(RevisionRepository).get_document(run.revision_id)
    raw_checks = rev_doc.get("checks")
    by_full_key: dict[str, dict[str, Any]] = {}
    if isinstance(raw_checks, list):
        for entry in raw_checks:
            if not isinstance(entry, Mapping):
                continue
            key = str(entry.get("key", "")).strip()
            owner = str(entry.get("owner", "")).strip()
            if not key:
                continue
            full_key = f"{owner}:{key}" if owner else key
            info: dict[str, Any] = {
                "check_key": full_key,
                "check_spec_id": str(entry["id"]),
                "key": key,
                "owner": owner,
                "kind": str(entry.get("kind", "command")),
                "title": entry.get("title"),
                "definition": entry.get("definition"),
            }
            by_full_key[full_key] = info
            by_full_key.setdefault(key, info)
    resolved: list[dict[str, Any]] = []
    for chk_key in task.checks:
        matched = by_full_key.get(chk_key)
        if matched is not None:
            info = {**matched, "check_key": chk_key}
            if stage is not None:
                info["check_execution_id"] = str(uuid5(stage.id, chk_key))
                info["round_no"] = stage.round_no
            resolved.append(info)
        else:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, f"Missing frozen check {chk_key}")
    return resolved


def bind_worker_checks(
    payload: dict[str, Any], stage: AttemptStage, prepared: list[dict[str, Any]]
) -> dict[str, Any]:
    """Bind the Rust results to the server's frozen list, never to client-provided keys."""
    results = payload.get("results")
    if (
        "checks" in payload
        or not isinstance(results, list)
        or type(payload.get("round_no")) is not int
        or payload["round_no"] != stage.round_no
    ):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID, "Expected one results array for the current checks round"
        )
    pending = {c["check_execution_id"]: c for c in prepared}
    checks: list[dict[str, Any]] = []
    for value in cast("list[Any]", results):
        if not isinstance(value, dict):
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid worker check")
        result = cast("dict[str, Any]", value)
        raw_exec_id = result.get("check_execution_id")
        check = pending.pop(raw_exec_id, None) if isinstance(raw_exec_id, str) else None
        if check is None or result.get("check_spec_id") != check["check_spec_id"]:
            raise ValidationFailed(ErrorCode.INVALID_REFERENCE, "Foreign, duplicated or stale check result")
        exit_code = result.get("exit_code")
        bad_exit = exit_code is not None and (type(exit_code) is not int or exit_code != 0)
        if result.get("state") == "passed" and (
            bad_exit or payload.get("tree_changed") is True or payload.get("worktree_dirty") is True
        ):
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE, "Cannot pass checks on failure or a changed tree"
            )
        checks.append(
            {
                "check_key": check["check_key"],
                "check_execution_id": check["check_execution_id"],
                "check_spec_id": check["check_spec_id"],
                "outcome": result.get("state"),
            }
        )
    if pending:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Incomplete worker check results")
    return {**payload, "checks": checks}


@dataclass(frozen=True)
class ReviewTarget:
    digest: str
    members: list[dict[str, Any]]
    authors: frozenset[str]


def review_target(uow: UnitOfWork, task: RunTask) -> ReviewTarget:
    """Derive the review input from the accepted unit outputs or this item's own execution."""
    prefix = task.display_key.removesuffix("#gate") + "/"
    candidates = [task]
    if task.kind.value == "item_gate":
        candidates = sorted(
            (
                t
                for t in uow.repo(RunTaskRepository).list_for_run(task.run_id)
                if t.display_key.startswith(prefix) and t.kind.value == "unit"
            ),
            key=lambda t: t.display_key,
        )
    members: list[dict[str, Any]] = []
    authors: set[str] = set()
    attempts = uow.repo(AttemptRepository)
    for candidate in candidates:
        if (
            candidate.current_attempt_id is None
            or not candidate.output_digest
            or (candidate.id != task.id and candidate.status is not TaskStatus.ACCEPTED)
        ):
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE, f"Missing candidate for {candidate.display_key}"
            )
        attempt = attempts.get(candidate.current_attempt_id)
        from .sealing_proofs import extract_sealed_outputs

        sealed_list = extract_sealed_outputs(attempt)
        sealed = next(
            (out for out in reversed(sealed_list) if out.get("manifest_digest") == candidate.output_digest),
            None,
        )
        if sealed is None:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Review requires a sealed candidate")
        stages = attempts.list_stages(attempt.id)
        source = next(
            (
                st
                for st in stages
                if str(st.id) == sealed["stage_record_id"]
                and st.stage_type == "agent_step"
                and st.state is StageState.SUCCEEDED
                and st.outcome_kind == "success"
            ),
            None,
        )
        session = (source.result_payload or {}).get("session_ref") if source else None
        if not isinstance(session, str) or not session.strip():
            raise PreconditionFailed(
                ErrorCode.NOT_ACCEPTABLE, "Missing author session_ref for independent review"
            )
        authors.add(session.strip())
        members.append(
            {
                "task": candidate.display_key,
                "digest": candidate.output_digest,
                "mounts": sealed["manifest"]["mounts"],
                "checks": list(candidate.checks),
            }
        )
    if not members:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Empty review target")
    digest = members[0]["digest"] if len(members) == 1 else str(canonical_digest(members))
    return ReviewTarget(digest, members, frozenset(authors))


def validate_review(payload: Mapping[str, Any], target: ReviewTarget) -> int:
    freshness = payload.get("freshness")
    if (
        not isinstance(freshness, Mapping)
        or cast("Mapping[str, Any]", freshness).get("tree_digest") != target.digest
    ):
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Review target changed or is missing")
    session = payload.get("session_ref")
    if not isinstance(session, str) or not session.strip() or session.strip() in target.authors:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "An independent reviewer session is required")
    findings = payload.get("findings")
    if not isinstance(findings, list):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Review findings must be an array")
    blockers = 0
    for entry in cast("list[Any]", findings):
        if not isinstance(entry, Mapping) or cast("Mapping[str, Any]", entry).get("severity") not in {
            "minor",
            "info",
            "suggestion",
        }:
            blockers += 1
    if payload.get("verdict") == "green" and blockers:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Green review contains blocking findings")
    return blockers


def validate_plan_paths(task: RunTask, bundle: ExecutionBundle, manifest: Mapping[str, Any]) -> None:
    if task.plan_id is None:
        return
    if task.kind.value not in {"item", "unit"} or task.work_kind in {"review", "research"}:
        raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, "Read-only task cannot seal output")
    exclusions = bundle.config_snapshot.get("planner.excluded_paths", {}).get(
        task.display_key.split("/")[0], ()
    )
    for entry in manifest["changed_paths"]:
        mount = entry["mount"]
        try:
            from .sealing_proofs import decode_and_validate_raw_path

            path = decode_and_validate_raw_path(entry["path_bytes"]).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid UTF-8 plan path") from exc
        allowed = task.declared_write_scope is None or any(
            row["mount"] == mount and covers(path, row["pattern"]) for row in task.declared_write_scope
        )
        forbidden = any(covers(path, rule.removeprefix(mount + ":")) for rule in exclusions)
        if not allowed or forbidden:
            raise PreconditionFailed(ErrorCode.NOT_ACCEPTABLE, f"Outside plan write scope: {mount}:{path}")
