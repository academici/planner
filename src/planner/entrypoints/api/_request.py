"""Shared HTTP JSON request-body reader for API route modules."""

from __future__ import annotations

import json
from typing import Any, cast

from planner.entrypoints.api._asgi import Request
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed

__all__ = ["read_json_body"]


async def read_json_body(
    request: Request,
    *,
    allow_empty: bool = False,
    required_message: str = "Request body is required",
) -> dict[str, Any]:
    """Decode a UTF-8 JSON object request body, raising ``ValidationFailed`` on invalid payloads."""
    raw = await request.body()
    if not raw:
        if allow_empty:
            return {}
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, required_message)
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Invalid JSON request body") from None
    if not isinstance(parsed, dict):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Request body must be a JSON object")
    return cast("dict[str, Any]", parsed)
