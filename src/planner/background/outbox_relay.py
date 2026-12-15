"""OutboxRelay background service: ticks one bounded relay pass outside long DB transactions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from .service_runner import BackgroundService, TickResult

__all__ = ["OutboxRelay", "OutboxRelayService", "RelayPass"]


class OutboxRelay(BackgroundService, Protocol):
    name: str = "outbox_relay"


class RelayPass(Protocol):
    def run_once(self) -> Mapping[Any, int]: ...


class OutboxRelayService:
    name: str = "outbox_relay"

    def __init__(self, relay: RelayPass) -> None:
        self._relay = relay

    def tick(self) -> TickResult:
        processed = sum(self._relay.run_once().values())
        return TickResult(processed, 0.0 if processed else None)
