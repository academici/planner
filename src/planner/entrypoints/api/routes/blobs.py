"""HTTP byte upload route for staged workspace blobs (``POST /api/v1/workspaces/{workspace_id}/blobs``)."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from planner.application_bus.client import EmbeddedClient
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute, JSONResponse, Request, Response, run_in_threadpool
from planner.entrypoints.api.auth import request_auth_basis
from planner.entrypoints.api.middleware import BodyPolicy
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed, error_for
from planner.kernel.ids import WorkspaceId
from planner.kernel.ports_uow import Surface

__all__ = ["BLOB_BODY_POLICIES", "build_blob_routes"]

_UPLOAD_PATH = "/api/v1/workspaces/{workspace_id}/blobs"
_OCTET_STREAM = "application/octet-stream"
_DEFAULT_UPLOAD_MAX_BYTES = 104_857_600

BLOB_BODY_POLICIES: tuple[BodyPolicy, ...] = (
    BodyPolicy(
        "POST",
        _UPLOAD_PATH,
        "artifacts.upload.max_bytes",
        _OCTET_STREAM,
        length_required=True,
        default_limit=_DEFAULT_UPLOAD_MAX_BYTES,
    ),
)


def _expected_digest(request: Request) -> str | None:
    skm_values = request.headers.getlist("skm-expected-digest")
    planner_values = request.headers.getlist("planner-expected-digest")
    if len(skm_values) > 1 or len(planner_values) > 1:
        raise error_for(ErrorCode.SCHEMA_INVALID, "Multiple expected digest headers")
    if skm_values and planner_values and skm_values[0] != planner_values[0]:
        raise error_for(ErrorCode.SCHEMA_INVALID, "Conflicting expected digest headers")
    if skm_values:
        return skm_values[0]
    if planner_values:
        return planner_values[0]
    return None


async def _upload_blob(app: App, request: Request) -> Response:
    basis = request_auth_basis(request)
    meta = request_meta(request)
    if meta.idempotency_key is None:
        raise error_for(
            ErrorCode.SCHEMA_INVALID,
            "Idempotency-Key is required",
            details={"field": "Idempotency-Key", "reason": "missing_idempotency_key"},
        )
    raw_ws = request.path_params.get("workspace_id")
    try:
        workspace_id = WorkspaceId(UUID(str(raw_ws)))
    except (TypeError, ValueError):
        raise ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "Invalid workspace_id",
            details={"field": "workspace_id", "reason": "not_a_uuid"},
        ) from None
    expected_digest = _expected_digest(request)
    media_types = request.query_params.getlist("media_type")
    if len(media_types) > 1:
        raise error_for(ErrorCode.SCHEMA_INVALID, "Multiple media_type query parameters")
    media_type = media_types[0] if media_types else _OCTET_STREAM
    raw_body = await request.body()

    def _run() -> dict[str, object]:
        client = app.client(actor=basis.actor, surface=Surface.API)
        if not isinstance(client, EmbeddedClient):
            raise TypeError("HTTP API requires an embedded control-plane client")
        bound = client.for_request(meta, auth_basis=basis)
        staged = bound.upload_blob(
            workspace_id,
            (raw_body,),
            size=len(raw_body),
            expected_digest=expected_digest,
            media_type=media_type,
        )
        return cast("dict[str, object]", staged.to_json())

    return JSONResponse(await run_in_threadpool(_run), status_code=201)


def build_blob_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct staged-blob upload routes."""

    async def upload(req: Request) -> Response:
        return await _upload_blob(app, req)

    return (AsgiRoute(_UPLOAD_PATH, upload, methods=("POST",), name="artifacts_upload_blob"),)
