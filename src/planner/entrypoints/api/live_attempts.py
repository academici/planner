"""In-process live session event buffer and SSE broadcaster for attempt streams."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Any
from uuid import UUID
from weakref import WeakKeyDictionary

__all__ = [
    "AttemptLiveBroker",
    "get_attempt_live_broker",
]

_MAX_BUFFER_EVENTS = 2000
_MAX_STREAMS = 256
_ENDED_STREAM_TTL_SECONDS = 300.0


def _empty_waiters() -> set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]:
    return set()


def _format_sse(event: str, data: Mapping[str, Any], event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    safe_event = event.replace("\r", "").replace("\n", "")
    lines.append(f"event: {safe_event}")
    lines.append(f"data: {json.dumps(dict(data), ensure_ascii=False, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


@dataclass(slots=True)
class _AttemptStreamState:
    events: deque[tuple[int, str, dict[str, Any]]] = field(
        default_factory=lambda: deque(maxlen=_MAX_BUFFER_EVENTS)
    )
    next_id: int = 1
    first_id: int = 1
    ended: bool = False
    ended_at: float | None = None
    waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = field(default_factory=_empty_waiters)


class AttemptLiveBroker:
    """Thread-safe buffered broadcaster for ``GET /api/v1/attempts/{id}/live``."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._streams: dict[UUID, _AttemptStreamState] = {}

    def _evict_locked(self, now: float) -> None:
        expired = [
            key
            for key, st in self._streams.items()
            if st.ended
            and not st.waiters
            and st.ended_at is not None
            and (now - st.ended_at) >= _ENDED_STREAM_TTL_SECONDS
        ]
        for key in expired:
            self._streams.pop(key, None)
        if len(self._streams) > _MAX_STREAMS:
            ended_idle = sorted(
                (
                    (st.ended_at or 0.0, key)
                    for key, st in self._streams.items()
                    if st.ended and not st.waiters
                ),
                key=lambda item: item[0],
            )
            excess = len(self._streams) - _MAX_STREAMS
            for _, key in ended_idle[:excess]:
                self._streams.pop(key, None)

    def publish_event(self, attempt_id: UUID, event_type: str, payload: Mapping[str, Any]) -> int:
        data = dict(payload)
        data.setdefault("type", event_type)
        with self._lock:
            self._evict_locked(monotonic())
            state = self._streams.setdefault(attempt_id, _AttemptStreamState())
            event_id = state.next_id
            state.next_id += 1
            if len(state.events) == _MAX_BUFFER_EVENTS:
                state.first_id += 1
            data.setdefault("seq", event_id)
            state.events.append((event_id, event_type, data))
            waiters = list(state.waiters)
        self._notify(waiters)
        return event_id

    def mark_ended(self, attempt_id: UUID) -> None:
        now = monotonic()
        with self._lock:
            state = self._streams.setdefault(attempt_id, _AttemptStreamState())
            state.ended = True
            if state.ended_at is None:
                state.ended_at = now
            self._evict_locked(now)
            waiters = list(state.waiters)
        self._notify(waiters)

    @staticmethod
    def _notify(waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]]) -> None:
        for loop, wake in waiters:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    async def subscribe(
        self,
        attempt_id: UUID,
        *,
        after: int = 0,
        keepalive_seconds: float = 15.0,
    ) -> AsyncGenerator[str]:
        loop = asyncio.get_running_loop()
        cursor = max(0, after)
        gap_frame: str | None = None
        wake = asyncio.Event()
        waiter = (loop, wake)
        with self._lock:
            state = self._streams.setdefault(attempt_id, _AttemptStreamState())
            if cursor > 0 and state.events and cursor + 1 < state.first_id:
                gap_frame = _format_sse(
                    "gap",
                    {
                        "reason": "buffer_evicted",
                        "after": cursor,
                        "oldest": state.first_id,
                    },
                    event_id=cursor + 1,
                )
                cursor = state.first_id - 1
            state.waiters.add(waiter)
        try:
            if gap_frame is not None:
                yield gap_frame
            while True:
                batch: list[tuple[int, str, dict[str, Any]]] = []
                ended = False
                with self._lock:
                    state = self._streams[attempt_id]
                    for ev_id, ev_type, payload in state.events:
                        if ev_id > cursor:
                            batch.append((ev_id, ev_type, payload))
                    ended = state.ended
                    wake.clear()
                for ev_id, ev_type, payload in batch:
                    cursor = ev_id
                    yield _format_sse(ev_type, payload, event_id=ev_id)
                if ended:
                    yield _format_sse("end", {})
                    return
                try:
                    await asyncio.wait_for(wake.wait(), timeout=keepalive_seconds)
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with self._lock:
                stream = self._streams.get(attempt_id)
                if stream is not None:
                    stream.waiters.discard(waiter)


_BROKERS_LOCK = Lock()
_BROKERS: WeakKeyDictionary[object, AttemptLiveBroker] = WeakKeyDictionary()


def get_attempt_live_broker(app: object) -> AttemptLiveBroker:
    """Return the ``AttemptLiveBroker`` bound to an ``App`` instance."""
    key = getattr(app, "bus", app)
    with _BROKERS_LOCK:
        broker = _BROKERS.get(key)
        if broker is None:
            broker = AttemptLiveBroker()
            _BROKERS[key] = broker
        return broker
