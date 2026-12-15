"""StallDetector background service: flags in-flight tasks without recent activity."""

from __future__ import annotations

from base64 import b32encode

from planner.kernel.clock import Clock
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.modules.execution.public import detect_stalls

from .service_runner import TickResult

__all__ = ["StallDetector"]


class StallDetector:
    name: str = "stall_detector"

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        clock: Clock,
        ids: IdGenerator,
        stall_after_seconds: int = 600,
        limit: int = 100,
    ) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        self._stall_after_seconds = stall_after_seconds
        self._limit = limit

    def tick(self) -> TickResult:
        now = self._clock.now()
        token = b32encode(self._ids.new_id().bytes).decode("ascii").rstrip("=")
        meta = RequestMeta(f"req_{token}", Surface.BACKGROUND, None, now, client=self.name)
        with self._uow_factory(meta) as uow:
            detected = detect_stalls(
                uow, now=now, stall_after_seconds=self._stall_after_seconds, limit=self._limit
            )
            uow.commit()
        count = len(detected)
        return TickResult(count, 0.0 if count == self._limit else None)
