"""Periodically rebuild learning confidence for every workspace."""

from base64 import b32encode
from typing import Any, Protocol

from planner.kernel.actor import SYSTEM_PRINCIPAL_ID, Actor, PrincipalKind
from planner.kernel.cancel import Cancelled
from planner.kernel.clock import Clock
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import ScopeId
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.kernel.scopes import ScopeKind, ScopeRegistry

from .service_runner import TickResult

__all__ = ["LearningRecompute"]


class _Bus(Protocol):
    def dispatch(self, cmd: object, *, actor: Actor, meta: RequestMeta) -> Any: ...


class _Registry(Protocol):
    def command_by_name(self, name: str) -> Any: ...


class LearningRecompute:
    name = "learning_recompute"

    def __init__(
        self,
        bus: _Bus,
        *,
        registry: _Registry,
        clock: Clock,
        ids: IdGenerator,
        uow_factory: UnitOfWorkFactory,
    ) -> None:
        self._bus = bus
        self._dto = registry.command_by_name("learning.recompute_confidence").dto
        self._clock = clock
        self._ids = ids
        self._uow_factory = uow_factory

    def _meta(self, *, write: bool = False, bucket: str | None = None) -> RequestMeta:
        identity = b32encode(self._ids.new_id().bytes).decode("ascii").rstrip("=")
        idem_key = f"learning:{bucket}" if (write and bucket) else None
        return RequestMeta(
            "req_" + identity,
            Surface.BACKGROUND,
            idem_key,
            self._clock.now(),
        )

    def tick(self) -> TickResult:
        after: ScopeId | None = None
        total = 0
        actor = Actor(SYSTEM_PRINCIPAL_ID, PrincipalKind.SERVICE, "system")
        first_error: Exception | None = None
        now = self._clock.now()
        time_bucket = now.strftime("%Y%m%d%H%M")
        while True:
            with self._uow_factory(self._meta(), readonly=True) as uow:
                batch = uow.repo(ScopeRegistry).list_scopes(after=after, limit=500)
            if not batch:
                if first_error is not None:
                    raise first_error
                return TickResult(total)
            after = batch[-1].id
            for scope in batch:
                if scope.kind is ScopeKind.WORKSPACE:
                    try:
                        result = self._bus.dispatch(
                            self._dto.from_json({"workspace_id": str(scope.id)}),
                            actor=actor,
                            meta=self._meta(write=True, bucket=f"{scope.id}:{time_bucket}"),
                        )
                        total += int(result["recomputed"])
                    except Cancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001 -- isolate per-workspace failure
                        if first_error is None:
                            first_error = exc
