"""Stored host configuration and instance plugin selection for a registered worker."""

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.actor import PrincipalKind
from planner.kernel.ids import ScopeId
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef, ScopeRegistry, scope_not_found
from planner.modules.settings.application.preview import Preview
from planner.modules.settings.application.write_flow import safe_value
from planner.modules.settings.domain.worker_config import PROJECT_WORKER_HOST_KEYS, PROJECT_WORKER_WORK_KEYS
from planner.modules.settings.generated.queries import GetHostConfig
from planner.modules.settings.generated.results import GetHostConfigResult, GetHostConfigResultPlugins
from planner.platform.config.keys import Chain, Level
from planner.platform.config.scopes import ScopeRef as ConfigScopeRef
from planner.platform.config.store import PackConfigSource, ScopeTree
from planner.platform.jsonc.digest import digest

__all__ = ["SPEC", "handle"]


def handle(query: GetHostConfig, ctx: QueryContext, uow: UnitOfWork) -> GetHostConfigResult:
    host = uow.repo(ScopeRegistry).get(ScopeId(query.host_id))
    if host.kind is not ScopeKind.HOST:
        raise scope_not_found()

    registry = ctx.config.registry
    scopes = uow.repo(ScopeTree)
    packs = uow.repo(PackConfigSource)
    host_ref = ConfigScopeRef(Level.HOST, host.id)
    effective = Preview(uow, registry, packs, host_ref).current(Chain.HOST)
    work = Preview(uow, registry, packs, scopes.instance_scope()).current(
        Chain.WORK, (*sorted(PROJECT_WORKER_WORK_KEYS), "plugins.allowed", "plugins.required")
    )
    invalid = (effective.invalid_keys().keys() & PROJECT_WORKER_HOST_KEYS) | (
        work.invalid_keys().keys() & PROJECT_WORKER_WORK_KEYS
    )
    values: JsonObject = {
        key: safe_value(registry.spec(key), config.get(key))
        for config, keys in ((effective, PROJECT_WORKER_HOST_KEYS), (work, PROJECT_WORKER_WORK_KEYS))
        for key in sorted((keys & frozenset(config.resolved_keys())) - invalid)
        if config.present(key)
    }
    return GetHostConfigResult(
        host_id=query.host_id,
        generation=effective.generation,
        pack_generation=effective.pack_generation,
        digest=digest(values),
        values=values,
        invalid=tuple(sorted(invalid)),
        plugins=GetHostConfigResultPlugins.from_json(
            {"allowed": work.get("plugins.allowed"), "required": work.get("plugins.required")}
        ),
    )


SPEC = QuerySpec(
    name="settings.get_host_config",
    dto=GetHostConfig,
    result=GetHostConfigResult,
    permission="config.read",
    scope_of=lambda q: ScopeRef(ScopeKind.HOST, ScopeId(q.host_id)),
    internal=False,
    allowed_kinds=frozenset({PrincipalKind.WORKER}),
    handler=handle,
)
