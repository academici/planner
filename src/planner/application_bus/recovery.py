"""Restore recovery bus construction and gateway guards."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from planner.application_bus.context import AuthBasis
from planner.application_bus.middleware import (
    GuardedBlobStore,
    RecoveryGuard,
    dto_json,
    require_restore_admission,
)
from planner.application_bus.subscribers import EventSinkRegistry
from planner.kernel.actor import Actor, PrincipalKind
from planner.kernel.gateways import GatewayTable
from planner.kernel.ports_uow import RequestMeta, Surface

if TYPE_CHECKING:
    from planner.application_bus.bus import Bus

__all__ = ["recovery_bus", "recovery_wiring"]

_ADMIN = frozenset(
    {
        "access.revoke_token",
        "workspace.register_host",
    }
)
_EXTERNAL = ("exports.", "integrations.", "plugins.")


def recovery_bus(guard: RecoveryGuard, **kwargs: Any) -> Bus:
    """Build a ``Bus`` subclass that enforces restore recovery admission rules."""
    from planner.application_bus.bus import Bus

    class RecoveryBus(Bus):
        guard: RecoveryGuard

        @override
        def dispatch(
            self,
            cmd: object,
            *,
            actor: Actor,
            meta: RequestMeta,
            auth_basis: AuthBasis | None = None,
        ) -> object:
            name = self._registry.command(type(cmd)).name
            receipt = guard.receipt()
            if receipt is None:
                require_restore_admission(meta.surface is Surface.CLI and name in _ADMIN, name)
            elif name.startswith(_EXTERNAL) or name in {"platform.retry_outbox", "workspace.bind_checkout"}:
                require_restore_admission(False, name)
            elif name == "execution.reconcile_external_effect":
                require_restore_admission(guard.allowed(name, str(dto_json(cmd).get("effect_id"))), name)
            elif name in {"execution.resume_run", "execution.start_autopilot"}:
                data = dto_json(cmd)
                require_restore_admission(
                    actor.kind is PrincipalKind.HUMAN
                    and guard.allowed(name, str(data.get("run_id") or data.get("project_id"))),
                    name,
                )
            return super().dispatch(cmd, actor=actor, meta=meta, auth_basis=auth_basis)

        @override
        def ask_with_meta(
            self,
            query: object,
            *,
            actor: Actor,
            meta: RequestMeta,
            auth_basis: AuthBasis | None = None,
        ) -> Any:
            name = self._registry.query(type(query)).name
            if name in {"settings.get_host_config", "exports.list_pending_notes"}:
                require_restore_admission(guard.receipt() is not None and name.startswith("settings."), name)
            return super().ask_with_meta(query, actor=actor, meta=meta, auth_basis=auth_basis)

    bus = RecoveryBus(**kwargs)
    bus.guard = guard
    return bus


def recovery_wiring(
    guard: RecoveryGuard | None,
    gateways: GatewayTable,
    blob_type: type | None,
    **kwargs: Any,
) -> tuple[Bus, GatewayTable]:
    """Wire a normal or restore-guarded ``Bus`` and ``GatewayTable``."""
    from planner.application_bus.bus import Bus

    if guard is None:
        return Bus(gateways=gateways, **kwargs), gateways
    entries = dict(gateways.entries)
    entries[EventSinkRegistry] = EventSinkRegistry(())
    if blob_type is not None and blob_type in entries:
        entries[blob_type] = GuardedBlobStore(entries[blob_type], guard)
    gateways = GatewayTable(entries, gateways.kind)
    return recovery_bus(guard, gateways=gateways, **kwargs), gateways
