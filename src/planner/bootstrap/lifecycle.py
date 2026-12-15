"""Server bind address parsing and event wakeup helpers."""

from __future__ import annotations

from collections.abc import Callable
from ipaddress import ip_address
from threading import Lock

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.ids import WorkspaceId

__all__ = [
    "InMemoryEventWakeups",
    "parse_bind",
]


def parse_bind(bind: str) -> tuple[str, int]:
    """Parse ``host:port`` or ``[ipv6]:port`` into ``(host, port)``."""
    value = bind.strip()
    if not value:
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID, "Bind address cannot be empty", details={"bind": bind}
        )
    if value.startswith("["):
        end = value.find("]")
        if end < 0 or end + 1 >= len(value) or value[end + 1] != ":":
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Invalid IPv6 bind address", details={"bind": bind}
            )
        host = value[1:end]
        raw_port = value[end + 2 :]
    else:
        host, sep, raw_port = value.rpartition(":")
        if not sep or not host:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID, "Bind address must be host:port", details={"bind": bind}
            )
    if not raw_port.isdigit():
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Invalid bind port", details={"bind": bind})
    port = int(raw_port)
    if not 0 <= port <= 65535:
        raise ValidationFailed(ErrorCode.CONFIG_INVALID, "Bind port out of range", details={"bind": bind})
    if host.lower() != "localhost":
        try:
            ip_address(host)
        except ValueError:
            if any(ch.isspace() for ch in host):
                raise ValidationFailed(
                    ErrorCode.CONFIG_INVALID, "Invalid bind host", details={"bind": bind}
                ) from None
    return host, port


class InMemoryEventWakeups:
    """In-process event wakeup broadcaster for memory-backed SSE streams."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._wake: Callable[[WorkspaceId], None] | None = None
        self._access_changed: Callable[[], None] | None = None

    def start(self, wake: Callable[[WorkspaceId], None]) -> None:
        with self._lock:
            self._wake = wake

    def stop(self) -> None:
        with self._lock:
            self._wake = None
            self._access_changed = None

    def set_access_change_callback(self, callback: Callable[[], None] | None) -> None:
        with self._lock:
            self._access_changed = callback

    def notify(self, workspace_id: WorkspaceId) -> None:
        with self._lock:
            wake = self._wake
        if wake is not None:
            wake(workspace_id)

    def notify_access_changed(self) -> None:
        with self._lock:
            callback = self._access_changed
        if callback is not None:
            callback()
