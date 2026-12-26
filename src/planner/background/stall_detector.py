"""StallDetector background service: flags in-flight tasks without recent activity."""

from __future__ import annotations

from base64 import b32encode
from datetime import datetime, timedelta

from planner.kernel.clock import Clock
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import TaskId
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.modules.execution.public import RunTaskRepository, TaskStalled

from .service_runner import TickResult

__all__ = ["StallDetector"]

_MAX_TRACKED_STALLS = 4096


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
        self._reported: dict[TaskId, datetime | None] = {}

    def tick(self) -> TickResult:
        now = self._clock.now()
        token = b32encode(self._ids.new_id().bytes).decode("ascii").rstrip("=")
        meta = RequestMeta(f"req_{token}", Surface.BACKGROUND, None, now, client=self.name)
        cutoff = now - timedelta(seconds=max(1, self._stall_after_seconds))
        count = 0
        with self._uow_factory(meta) as uow:
            stalled = uow.repo(RunTaskRepository).list_stalled(cutoff=cutoff, limit=self._limit)
            current_ids = {task.id for task in stalled}
            for stale_id in list(self._reported):
                if stale_id not in current_ids:
                    self._reported.pop(stale_id, None)
            for task in stalled:
                if task.id in self._reported and self._reported[task.id] == task.last_activity_at:
                    continue
                idle = (
                    int((now - task.last_activity_at).total_seconds())
                    if task.last_activity_at
                    else self._stall_after_seconds
                )
                uow.record(
                    TaskStalled(
                        run_id=task.run_id,
                        workspace_id=task.workspace_id,
                        task_id=task.id,
                        idle_seconds=max(0, idle),
                    )
                )
                if len(self._reported) >= _MAX_TRACKED_STALLS:
                    self._reported.pop(next(iter(self._reported)))
                self._reported[task.id] = task.last_activity_at
                count += 1
            uow.commit()
        return TickResult(count, None)
