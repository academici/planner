"""Liveness and readiness probes separated from operational API endpoints."""

from __future__ import annotations

from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Literal

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PlannerError

from ._asgi import JSONResponse, Request, run_in_threadpool

__all__ = ["Health"]

_FORCE_COALESCE_SECONDS = 1.0


class Health:
    """Tracks database connectivity and schema compatibility without applying migrations."""

    def __init__(
        self,
        schema_check: Callable[[], ErrorCode | None] | None = None,
        *,
        background_enabled: bool = True,
    ) -> None:
        self._check = schema_check or (lambda: None)
        self._lock = Lock()
        self._last_checked: float | None = None
        self.database_ok: bool = True
        self.schema_error: ErrorCode | None = None
        self.background_enabled: bool = background_enabled
        self.interval: float = 30.0
        self.on_incompatible: Callable[[], None] | None = None
        self._refresh_sync(force=True)

    def _refresh_sync(self, *, force: bool = False) -> None:
        with self._lock:
            now = monotonic()
            if self._last_checked is not None:
                age = now - self._last_checked
                min_gap = _FORCE_COALESCE_SECONDS if force else self.interval
                if age < min_gap:
                    return
            self._last_checked = now
            try:
                error = self._check()
            except PlannerError as err:
                if err.code is ErrorCode.BACKEND_UNAVAILABLE:
                    self.database_ok = False
                    self.schema_error = None
                    return
                self.database_ok = True
                self.schema_error = err.code
                return
            except Exception:  # noqa: BLE001 -- backend probe failure marks DB unavailable
                self.database_ok = False
                self.schema_error = None
                return
            self.database_ok = True
            self.schema_error = error
        if error is not None and self.on_incompatible is not None:
            self.on_incompatible()

    async def refresh(self, *, force: bool = False) -> None:
        await run_in_threadpool(self._refresh_sync, force=force)

    def _schema_label(self) -> Literal["ok", "not_migrated", "too_new", "invalid"]:
        if self.schema_error is None:
            return "ok"
        if self.schema_error is ErrorCode.SCHEMA_NOT_MIGRATED:
            return "not_migrated"
        if self.schema_error is ErrorCode.SCHEMA_TOO_NEW:
            return "too_new"
        return "invalid"

    async def live(self, _request: Request) -> JSONResponse:
        return JSONResponse({"status": "live"}, status_code=200)

    async def ready(self, _request: Request) -> JSONResponse:
        await self.refresh(force=True)
        ready = self.database_ok and self.schema_error is None
        payload = {
            "status": "ready" if ready else "not_ready",
            "checks": {
                "database": "ok" if self.database_ok else "fail",
                "schema": self._schema_label(),
                "background": "ok" if self.background_enabled else "disabled",
            },
        }
        return JSONResponse(payload, status_code=200 if ready else 503)
