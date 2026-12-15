"""TimeoutEnforcer background service: enforces authoritative run deadlines."""

from __future__ import annotations

from base64 import b32encode

from planner.kernel.clock import Clock
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.modules.execution.public import enforce_timeouts

from .service_runner import TickResult

__all__ = ["TimeoutEnforcer"]


class TimeoutEnforcer:
    name: str = "timeout_enforcer"

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        clock: Clock,
        ids: IdGenerator,
        limit: int = 100,
    ) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        self._limit = limit

    def tick(self) -> TickResult:
        now = self._clock.now()
        token = b32encode(self._ids.new_id().bytes).decode("ascii").rstrip("=")
        meta = RequestMeta(f"req_{token}", Surface.BACKGROUND, None, now, client=self.name)
        with self._uow_factory(meta) as uow:
            failed = enforce_timeouts(uow, now=now, limit=self._limit)
            uow.commit()
        return TickResult(failed, 0.0 if failed == self._limit else None)
