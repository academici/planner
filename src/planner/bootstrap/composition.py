"""Control-plane composition root for embedded memory and PostgreSQL deployments."""

from __future__ import annotations

import hmac
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from types import MappingProxyType
from uuid import UUID
from zlib import crc32

from planner.adapters.memory.artifacts.blob_coordination import bind_memory_artifacts
from planner.adapters.memory.core.state import MemoryBackendState
from planner.adapters.memory.uow import InMemoryBackend, MemoryRepoFactories
from planner.application_bus.bus import Bus, RetryPolicy
from planner.application_bus.client import PlannerClient, embedded_client_factory
from planner.application_bus.host import HostServices
from planner.application_bus.middleware import StoredScopeChain
from planner.application_bus.ports import Authorizer
from planner.application_bus.registry import BusRegistry
from planner.background.service_runner import BackgroundService
from planner.bootstrap.adapters import memory_repository_table
from planner.bootstrap.lifecycle import InMemoryEventWakeups
from planner.bootstrap.modules import MANIFESTS, select_modules
from planner.bootstrap.plugins import LoadedPlugin
from planner.bootstrap.schema_loader import build_schema_registry, build_settings_registry
from planner.kernel.actor import Actor
from planner.kernel.clock import Clock
from planner.kernel.entropy import EntropySource
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable
from planner.kernel.gateways import GatewayTable
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import HostId, ScopeId
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.roles import KNOWN_PERMISSIONS
from planner.modules.access.ports import TokenPepperSource
from planner.modules.access.public import RbacAuthorizer, TokenSecret, authenticate_token
from planner.modules.artifacts.application.upload import bind_embedded_upload
from planner.platform.config.bootstrap import WebAuthConfig
from planner.platform.config.loader import ConfigLoader
from planner.platform.config.registry import SettingsRegistry
from planner.platform.config.store import EmptyPackConfigSource
from planner.platform.logging.redaction import Redactor
from planner.platform.schema.registry import SchemaRegistry
from planner.platform.system_clock import SystemClock
from planner.platform.system_entropy import SystemEntropy
from planner.platform.system_ids import Uuid7Generator

__all__ = [
    "App",
    "StaticTokenPepper",
    "build_app",
    "build_memory_app",
    "token_authenticator",
]

_DEFAULT_INSTANCE_ID = UUID("01900000-0000-7000-8000-000000000001")
_DEFAULT_PEPPER = b"planner-default-dev-pepper-32bytes!"
_IDEMPOTENCY_TTL = timedelta(hours=24)
_ORCH_WORKER_SECRET_RE = re.compile(r"skm_((?:live_)?[a-z2-7]{8})_([A-Za-z0-9_-]{43})(?:_([0-9a-f]{8}))?")


def _normalize_orch_worker_secret(secret: str) -> str:
    """Map validated ``orch-worker`` ``skm_*`` step secrets to canonical ``planner_*`` wire form."""
    match = _ORCH_WORKER_SECRET_RE.fullmatch(secret)
    if match is None:
        return secret
    prefix, random, checksum = match.group(1), match.group(2), match.group(3)
    if prefix.startswith("live_"):
        if checksum is None:
            return secret
        body = f"skm_{prefix}_{random}"
        expected = f"{crc32(body.encode('ascii')) & 0xFFFFFFFF:08x}"
        if not hmac.compare_digest(checksum, expected):
            return secret
    elif checksum is not None:
        return secret
    return str(TokenSecret(prefix=prefix, random=random))


class StaticTokenPepper:
    """In-memory ``TokenPepperSource`` gateway."""

    def __init__(self, value: bytes) -> None:
        self._value = value

    def pepper(self) -> bytes:
        return self._value


def token_authenticator(
    uow_factory: UnitOfWorkFactory,
    pepper_source: TokenPepperSource,
    clock: Clock,
) -> Callable[[str], Actor]:
    """Authenticate a Bearer secret in a short read-only unit of work."""

    def _authenticate(secret: str) -> Actor:
        normalized = _normalize_orch_worker_secret(secret)
        meta = RequestMeta("api-token-auth", Surface.API, None, clock.now())
        with uow_factory(meta, readonly=True) as uow:
            return authenticate_token(uow, normalized, pepper=pepper_source.pepper(), now=clock.now())

    return _authenticate


@dataclass(frozen=True, slots=True)
class App:
    """Composed planner control-plane application."""

    bus: Bus
    schemas: SchemaRegistry
    settings: SettingsRegistry
    config: ConfigLoader
    uow_factory: UnitOfWorkFactory
    gateways: GatewayTable
    host: HostServices | None
    services: tuple[BackgroundService, ...]
    instance_id: UUID
    host_id: HostId | None
    client_factory: Callable[[Actor, Surface], PlannerClient] | None = field(default=None, repr=False)
    closers: tuple[Callable[[], None], ...] = field(default=(), repr=False)
    authenticator: Callable[[str], Actor] | None = field(default=None, repr=False)
    plugins: tuple[LoadedPlugin, ...] = field(default=(), repr=False)
    closed: list[bool] = field(default_factory=lambda: [False], repr=False, compare=False)
    web_auth: WebAuthConfig = field(default_factory=WebAuthConfig)
    clock: Clock = field(default_factory=SystemClock, repr=False)
    ids: IdGenerator = field(default_factory=lambda: Uuid7Generator(SystemClock()), repr=False)
    redactor: Redactor = field(default_factory=Redactor, repr=False)
    event_wakeups: InMemoryEventWakeups | None = field(default=None, repr=False)
    disabled_modules: frozenset[str] = field(default_factory=frozenset[str])
    backend: InMemoryBackend | None = field(default=None, repr=False)

    def client(self, *, actor: Actor, surface: Surface) -> PlannerClient:
        if self.client_factory is None:
            raise CapabilityUnavailable(
                ErrorCode.CAPABILITY_UNAVAILABLE,
                "this composition has no client factory",
            )
        return self.client_factory(actor, surface)

    def authenticate(self, secret: str) -> Actor:
        if self.authenticator is None:
            raise CapabilityUnavailable(
                ErrorCode.CAPABILITY_UNAVAILABLE,
                "this composition has no token authenticator",
            )
        return self.authenticator(secret)

    def close(self) -> None:
        if self.closed[0]:
            return
        self.closed[0] = True
        for closer in self.closers:
            closer()


def _seed_instance_scope(backend: InMemoryBackend, instance_id: UUID, clock: Clock) -> None:
    meta = RequestMeta("bootstrap-instance-scope", Surface.BACKGROUND, None, clock.now())
    with backend.uow_factory()(meta, readonly=False) as uow:
        scopes = uow.repo(ScopeRegistry)
        try:
            scopes.get(ScopeId(instance_id))
        except Exception:  # noqa: BLE001 -- seed instance scope when missing
            scopes.create(
                ScopeId(instance_id),
                ScopeKind.INSTANCE,
                parent=None,
                workspace_id=None,
            )
            uow.commit()


def build_memory_app(  # noqa: PLR0913 -- explicit dependency injection for tests and local embedded mode
    *,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
    entropy: EntropySource | None = None,
    pepper: bytes = _DEFAULT_PEPPER,
    instance_id: UUID = _DEFAULT_INSTANCE_ID,
    web_auth: WebAuthConfig | None = None,
    disabled_modules: Iterable[str] = (),
    extra_repositories: MemoryRepoFactories = MappingProxyType({}),
    authorizer: Authorizer | None = None,
    state: MemoryBackendState | None = None,
) -> App:
    """Compose a complete in-memory planner ``App`` for integration tests and local embedded runs."""
    effective_clock = clock or SystemClock()
    effective_ids = ids or Uuid7Generator(effective_clock)
    effective_entropy = entropy or SystemEntropy()
    active_manifests, disabled = select_modules(MANIFESTS, disabled=disabled_modules)

    schemas = build_schema_registry(MANIFESTS, disabled_modules=disabled)
    permission_catalog = frozenset(KNOWN_PERMISSIONS) | frozenset(
        perm for manifest in MANIFESTS for perm in manifest.permissions
    )
    registry = BusRegistry.build(
        active_manifests,
        schemas=schemas,
        permission_catalog=permission_catalog,
        disabled_modules=disabled,
    )

    settings_reg = build_settings_registry(schemas, active_manifests)
    config_loader = ConfigLoader(settings_reg, EmptyPackConfigSource())

    pepper_gateway = StaticTokenPepper(pepper)

    factories = memory_repository_table(extra_repositories)
    backend = InMemoryBackend(
        factories=factories,
        schemas=schemas,
        subscriptions={},
        ids=effective_ids,
        clock=effective_clock,
        state=state,
    )
    _seed_instance_scope(backend, instance_id, effective_clock)
    uow_factory = backend.uow_factory()
    artifact_gateways = bind_memory_artifacts(backend.committed, None, effective_clock)
    gateways = GatewayTable({TokenPepperSource: pepper_gateway, **artifact_gateways}, "control_plane_gateway")

    effective_authorizer = authorizer or RbacAuthorizer(effective_clock)
    scopes = StoredScopeChain()
    bus = Bus(
        registry=registry,
        schemas=schemas,
        uow_factory=uow_factory,
        authorizer=effective_authorizer,
        scopes=scopes,
        config=config_loader,
        clock=effective_clock,
        ids=effective_ids,
        entropy=effective_entropy,
        gateways=gateways,
        retry=RetryPolicy(),
        idempotency_ttl=_IDEMPOTENCY_TTL,
    )
    upload_callbacks = bind_embedded_upload(
        uow_factory=uow_factory,
        authorizer=effective_authorizer,
        scopes=scopes,
        config=config_loader,
        gateways=gateways,
        clock=effective_clock,
        ids=effective_ids,
        dispatch=bus.dispatch,
        ask=bus.ask,
    )
    client_factory = embedded_client_factory(
        bus,
        uow_factory,
        surface=Surface.API,
        ids=effective_ids,
        clock=effective_clock,
        backend="memory",
        callbacks=upload_callbacks,
    )
    wakeups = InMemoryEventWakeups()
    return App(
        bus=bus,
        schemas=schemas,
        settings=settings_reg,
        config=config_loader,
        uow_factory=uow_factory,
        gateways=gateways,
        host=None,
        services=(),
        instance_id=instance_id,
        host_id=None,
        client_factory=client_factory,
        authenticator=token_authenticator(uow_factory, pepper_gateway, effective_clock),
        web_auth=web_auth or WebAuthConfig(),
        clock=effective_clock,
        ids=effective_ids,
        redactor=Redactor(),
        event_wakeups=wakeups,
        disabled_modules=disabled,
        backend=backend,
    )


def build_app(
    *,
    backend: str = "memory",
    disabled_modules: Iterable[str] = (),
    web_auth: WebAuthConfig | None = None,
    settings_overrides: JsonObject | None = None,
) -> App:
    """High-level composition entrypoint (memory backend supported offline without PostgreSQL)."""
    del settings_overrides
    if backend == "memory":
        return build_memory_app(disabled_modules=disabled_modules, web_auth=web_auth)
    raise CapabilityUnavailable(
        ErrorCode.CAPABILITY_UNAVAILABLE,
        f"Backend {backend!r} requires PostgreSQL runtime configuration",
        details={"backend": backend},
    )
