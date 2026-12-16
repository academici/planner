"""Client protocol version negotiation header check."""

from __future__ import annotations

import re
from typing import NamedTuple

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import error_for

from ._asgi import Request

__all__ = ["check_version", "check_worker_version"]

_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:[-+][A-Za-z0-9.-]+)?$")
_STRICT_SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


class _SemVer(NamedTuple):
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...]


def _parse(version: str) -> tuple[int, int, int] | None:
    match = _SEMVER.fullmatch(version.strip())
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def _parse_semver(version: str) -> _SemVer | None:
    match = _STRICT_SEMVER.fullmatch(version)
    if match is None:
        return None
    prerelease = tuple(match[4].split(".")) if match[4] is not None else ()
    return _SemVer(int(match[1]), int(match[2]), int(match[3]), prerelease)


def _compare_prerelease_id(id_a: str, id_b: str) -> int:
    a_num, b_num = id_a.isdigit(), id_b.isdigit()
    if a_num and b_num:
        return (int(id_a) > int(id_b)) - (int(id_a) < int(id_b))
    if a_num != b_num:
        return -1 if a_num else 1
    return (id_a > id_b) - (id_a < id_b)


def _compare_semver(a: _SemVer, b: _SemVer) -> int:
    core_a = (a.major, a.minor, a.patch)
    core_b = (b.major, b.minor, b.patch)
    if core_a != core_b:
        return -1 if core_a < core_b else 1
    if not a.prerelease or not b.prerelease:
        return (not a.prerelease) - (not b.prerelease)
    for id_a, id_b in zip(a.prerelease, b.prerelease, strict=False):
        diff = _compare_prerelease_id(id_a, id_b)
        if diff != 0:
            return diff
    return (len(a.prerelease) > len(b.prerelease)) - (len(a.prerelease) < len(b.prerelease))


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


def check_worker_version(raw_version: object, minimum: str) -> None:
    """Reject workers with an incompatible or below-minimum ``worker_version``."""
    if raw_version is None:
        return
    if not isinstance(raw_version, str):
        raise error_for(
            ErrorCode.SCHEMA_INVALID,
            "Invalid worker_version",
            details={"field": "worker_version"},
        )
    worker = _parse_semver(raw_version)
    if worker is None:
        raise error_for(
            ErrorCode.SCHEMA_INVALID,
            "Invalid worker_version",
            details={"field": "worker_version"},
        )
    floor = _parse_semver(minimum) or _SemVer(0, 1, 0, ())
    if _compare_semver(worker, floor) < 0:
        raise error_for(
            ErrorCode.CLIENT_TOO_OLD,
            f"Worker version {raw_version} is below minimum {minimum}",
            details={"worker_version": raw_version, "min_worker_version": minimum},
        )
    if worker.major != floor.major or (floor.major == 0 and worker.minor != floor.minor):
        raise error_for(
            ErrorCode.SCHEMA_INVALID,
            f"Worker version {raw_version} is incompatible with protocol line {floor.major}.{floor.minor}.x",
            details={"worker_version": raw_version, "min_worker_version": minimum},
        )
