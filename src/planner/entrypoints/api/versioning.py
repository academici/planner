"""Client protocol version negotiation header check."""

from __future__ import annotations

import re

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import error_for

from ._asgi import Request

__all__ = ["check_version"]

_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:[-+][A-Za-z0-9.-]+)?$")


def _parse(version: str) -> tuple[int, int, int] | None:
    match = _SEMVER.fullmatch(version.strip())
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def check_version(request: Request, minimum: str) -> None:
    """Reject clients announcing a version lower than ``minimum`` with HTTP 426."""
    values = request.headers.getlist("planner-client-version")
    if not values:
        return
    if len(values) != 1:
        raise error_for(ErrorCode.SCHEMA_INVALID, "Invalid Planner-Client-Version header")
    client = _parse(values[0])
    floor = _parse(minimum)
    if client is None:
        raise error_for(ErrorCode.SCHEMA_INVALID, "Invalid Planner-Client-Version header")
    if floor is not None and client < floor:
        raise error_for(
            ErrorCode.CLIENT_TOO_OLD,
            f"Client version {values[0]} is below minimum {minimum}",
            details={"client_version": values[0], "min_client_version": minimum},
        )
