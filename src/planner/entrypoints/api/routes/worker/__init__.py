"""Worker claim, lease heartbeat, stage execution, release, and context finalization routes."""

from __future__ import annotations

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, Request, Response
from planner.entrypoints.api.middleware import BodyPolicy

from ._shared import worker_request_digest as _worker_request_digest
from .checks_review import ReviewTarget as _ReviewTarget
from .checks_review import bind_worker_checks as _bind_worker_checks
from .checks_review import validate_plan_paths as _validate_plan_paths
from .checks_review import validate_review as _validate_review
from .claim_heartbeat import assignment_heartbeat, claim_assignment, worker_heartbeat
from .context import finalize_manifest
from .failures import report_attempt_failure
from .sealing_proofs import seal_output as _seal_output
from .stages import release_assignment, start_stage
from .stages import stage_result as _stage_result

__all__ = [
    "WORKER_BODY_POLICIES",
    "_ReviewTarget",
    "_bind_worker_checks",
    "_seal_output",
    "_stage_result",
    "_validate_plan_paths",
    "_validate_review",
    "_worker_request_digest",
    "build_worker_routes",
]

WORKER_BODY_POLICIES: tuple[BodyPolicy, ...] = (
    BodyPolicy("POST", "/api/v1/worker/heartbeat", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/worker/assignments/claim", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/worker/assignments/{assignment_id}/heartbeat", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/worker/assignments/{assignment_id}/stages", allow_empty_body=False),
    BodyPolicy(
        "POST",
        "/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
        allow_empty_body=False,
    ),
    BodyPolicy("POST", "/api/v1/worker/assignments/{assignment_id}/outputs", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/worker/assignments/{assignment_id}/release", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/worker/assignments/{assignment_id}/failure", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/context-manifests/{manifest_id}/finalize", allow_empty_body=False),
)


def build_worker_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct worker claim/heartbeat/stage/output/release/failure/finalization routes."""

    async def hb(req: Request) -> Response:
        return await worker_heartbeat(app, req)

    async def claim(req: Request) -> Response:
        return await claim_assignment(app, req)

    async def assign_hb(req: Request) -> Response:
        return await assignment_heartbeat(app, req)

    async def start(req: Request) -> Response:
        return await start_stage(app, req)

    async def seal(req: Request) -> Response:
        return await _seal_output(app, req)

    async def result(req: Request) -> Response:
        return await _stage_result(app, req)

    async def release(req: Request) -> Response:
        return await release_assignment(app, req)

    async def failure(req: Request) -> Response:
        return await report_attempt_failure(app, req)

    async def finalize(req: Request) -> Response:
        return await finalize_manifest(app, req)

    return (
        AsgiRoute("/api/v1/worker/heartbeat", hb, methods=("POST",), name="worker_heartbeat"),
        AsgiRoute(
            "/api/v1/worker/assignments/claim", claim, methods=("POST",), name="worker_claim_assignment"
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/heartbeat",
            assign_hb,
            methods=("POST",),
            name="worker_assignment_heartbeat",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/stages",
            start,
            methods=("POST",),
            name="worker_begin_stage",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/outputs",
            seal,
            methods=("POST",),
            name="worker_seal_output",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result",
            result,
            methods=("POST",),
            name="worker_record_stage_result",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/release",
            release,
            methods=("POST",),
            name="worker_release_assignment",
        ),
        AsgiRoute(
            "/api/v1/worker/assignments/{assignment_id}/failure",
            failure,
            methods=("POST",),
            name="worker_report_attempt_failure",
        ),
        AsgiRoute(
            "/api/v1/context-manifests/{manifest_id}/finalize",
            finalize,
            methods=("POST",),
            name="worker_finalize_context_manifest",
        ),
    )
