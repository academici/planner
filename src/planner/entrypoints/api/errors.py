"""Catalog-owned HTTP statuses and RFC 9457 ``application/problem+json`` responses."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from planner.kernel.error_codes import CATALOG, ErrorCategory, ErrorCode
from planner.kernel.errors import PlannerError, error_for
from planner.kernel.json_types import JsonObject
from planner.platform.logging.redaction import Redactor

from ._asgi import JSONResponse, Request

__all__ = ["HTTP_STATUS", "problem_response"]

HTTP_STATUS = MappingProxyType({code: info.http_status for code, info in CATALOG.items()})


def problem_response(
    request: Request,
    error: Exception,
    *,
    status_override: int | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Never serialize an unknown exception, its cause, or internal error details."""
    if not isinstance(error, PlannerError) or error.category is ErrorCategory.INTERNAL:
        error = error_for(ErrorCode.INTERNAL_ERROR, "Internal error")
    effective_status = status_override if status_override is not None else HTTP_STATUS[error.code]
    redactor: Redactor = getattr(request.state, "redactor", Redactor())
    document: JsonObject = {
        "type": f"urn:planner:error:{error.code}",
        "title": error.code.value.replace("_", " ").capitalize(),
        "status": effective_status,
        "code": error.code.value,
        "category": error.category.value,
        "detail": redactor.text(error.message),
        "details": redactor.document(dict(error.details)),
        "retryable": error.retryable,
        "request_id": getattr(request.state, "request_id", ""),
        "instance": str(request.scope.get("path", "")),
    }
    headers: dict[str, str] = {}
    if error.category is ErrorCategory.UNAUTHENTICATED:
        headers["WWW-Authenticate"] = "Bearer"
    if error.category is ErrorCategory.BACKEND and error.retryable:
        headers["Retry-After"] = "2"
    elif error.code is ErrorCode.AUTH_RATE_LIMITED:
        retry_after = error.details.get("retry_after")
        headers["Retry-After"] = (
            str(retry_after) if isinstance(retry_after, int) and retry_after > 0 else "60"
        )
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        document,
        status_code=effective_status,
        headers=headers,
        media_type="application/problem+json",
    )
