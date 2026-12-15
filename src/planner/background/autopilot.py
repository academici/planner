"""Autopilot background service: ticks approved project runs via ``orch_native.select_ready_tasks``."""

from __future__ import annotations

from base64 import b32encode
from collections.abc import Callable, Iterable

from planner.kernel.cancel import Cancelled
from planner.kernel.clock import Clock
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import ProjectId
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.modules.execution.public import autopilot_tick

from .service_runner import TickResult

__all__ = ["Autopilot"]


def _meta(ids: IdGenerator, clock: Clock) -> RequestMeta:
    token = b32encode(ids.new_id().bytes).decode("ascii").rstrip("=")
    return RequestMeta(
        request_id=f"req_{token}",
        surface=Surface.BACKGROUND,
        idempotency_key=None,
        received_at=clock.now(),
        client="autopilot",
    )


class Autopilot:
    name: str = "autopilot"

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        clock: Clock,
        ids: IdGenerator,
        projects: Callable[[], Iterable[ProjectId]],
        limit_per_run: int = 10,
    ) -> None:
        if type(limit_per_run) is not int or limit_per_run < 1:
            raise ValueError("limit_per_run must be a positive integer")
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        self._projects = projects
        self._limit = limit_per_run

    def tick(self) -> TickResult:
        processed = 0
        first_error: Exception | None = None
        for project_id in self._projects():
            try:
                tick_now = self._clock.now()
                with self._uow_factory(_meta(self._ids, self._clock)) as uow:
                    ready_map = autopilot_tick(uow, project_id=project_id, limit=self._limit, now=tick_now)
                    uow.commit()
                processed += sum(len(tasks) for tasks in ready_map.values())
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate per-project failures
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        return TickResult(processed)
