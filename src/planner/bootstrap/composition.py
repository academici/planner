"""Control-plane composition root for embedded memory and PostgreSQL deployments."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from uuid import UUID

from planner.adapters.memory.artifacts.blob_coordination import bind_memory_artifacts
from planner.adapters.memory.core.state import MemoryBackendState
from planner.adapters.memory.uow import InMemoryBackend, MemoryRepoFactories
from planner.application_bus.bus import Bus, RetryPolicy
from planner.application_bus.client import PlannerClient, embedded_client_factory
from planner.application_bus.host import HostServices
from planner.application_bus.middleware import StoredScopeChain
from planner.application_bus.ports import AuditLog, Authorizer, IdempotencyStore
from planner.application_bus.registry import BusRegistry
from planner.background.service_runner import BackgroundService
from planner.bootstrap.adapters import memory_repository_table, postgres_repository_table
from planner.bootstrap.lifecycle import InMemoryEventWakeups
from planner.bootstrap.modules import MANIFESTS, select_modules
from planner.bootstrap.plugins import LoadedPlugin
from planner.bootstrap.schema_loader import build_schema_registry, build_settings_registry
from planner.kernel.actor import Actor
from planner.kernel.clock import Clock
from planner.kernel.entropy import EntropySource
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, Conflict, NotFound, ValidationFailed
from planner.kernel.gateways import GatewayTable
from planner.kernel.id_generator import IdGenerator
from planner.kernel.ids import HostId, ScopeId
from planner.kernel.ports_uow import RequestMeta, Surface, UnitOfWorkFactory
from planner.kernel.scopes import ScopeKind, ScopeRegistry
from planner.modules.access.domain.roles import KNOWN_PERMISSIONS
from planner.modules.access.ports import TokenPepperSource
from planner.modules.access.public import (
    RbacAuthorizer,
    authenticate_token,
    normalize_worker_secret,
)
from planner.modules.artifacts.application.upload import bind_embedded_upload
from planner.modules.artifacts.ports import BlobStore
from planner.platform.config.bootstrap import WebAuthConfig
from planner.platform.config.loader import ConfigLoader
from planner.platform.config.registry import SettingsRegistry
from planner.platform.config.store import ConfigStore, EmptyPackConfigSource, PackConfigSource
from planner.platform.fs.storage_budget import StorageBudget, StorageOwnerIdentity
from planner.platform.logging.redaction import Redactor
from planner.platform.logging.setup import register_secret as register_log_secret
from planner.platform.process.identity import ProcessIdentity, identity_of, is_same_process
from planner.platform.schema.registry import SchemaRegistry
from planner.platform.system_clock import SystemClock
from planner.platform.system_entropy import SystemEntropy
from planner.platform.system_ids import Uuid7Generator

if TYPE_CHECKING:
    from planner.adapters.postgres.events import EventListener

__all__ = [
    "App",
    "StaticTokenPepper",
    "build_app",
    "build_memory_app",
    "token_authenticator",
]

_DEFAULT_INSTANCE_ID = UUID("01900000-0000-7000-8000-000000000001")
_DEFAULT_PEPPER = b"planner-default-dev-pepper-32bytes!"
_MIN_PG_PEPPER_BYTES = 32
_IDEMPOTENCY_TTL = timedelta(hours=24)


def _normalize_orch_worker_secret(secret: str) -> str:
    """Delegate ``skm_*`` step secret normalization to ``access.public.normalize_worker_secret``."""
    return normalize_worker_secret(secret)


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
    event_wakeups: InMemoryEventWakeups | EventListener | None = field(default=None, repr=False)
    disabled_modules: frozenset[str] = field(default_factory=frozenset[str])
    backend: InMemoryBackend | None = field(default=None, repr=False)
    schema_check: Callable[[], ErrorCode | None] | None = field(default=None, repr=False)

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
        first: BaseException | None = None
        for closer in self.closers:
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - keep closing the rest
                first = first or exc
        if first is not None:
            raise first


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
        subscriptions=registry.subscription_index(),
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


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path if path.exists() else path.parent).free


def _storage_owner_id() -> StorageOwnerIdentity:
    ident = identity_of(os.getpid())
    if ident is not None and ident.boot_id and ident.start_ticks is not None:
        return StorageOwnerIdentity(ident.boot_id, ident.pid, str(ident.start_ticks))
    return StorageOwnerIdentity("local-boot", os.getpid(), "0")


def _storage_owner_alive(owner: StorageOwnerIdentity) -> bool | None:
    if owner.boot_id == "local-boot":
        return owner.pid == os.getpid()
    try:
        return is_same_process(ProcessIdentity(owner.pid, int(owner.start_identity), owner.boot_id))
    except (OSError, ValueError):
        return None


def _pg_dsn(overrides: Mapping[str, Any]) -> str:
    raw = overrides.get("storage.postgres.dsn")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    for env_key in (
        "PLANNER_PG_DSN",
        "SKM_PG_DSN",
        "PLANNER_TEST_DATABASE_URL",
        "PLANNER_DATABASE_URL",
        "DATABASE_URL",
    ):
        env_val = os.environ.get(env_key)
        if env_val and env_val.strip():
            return env_val.strip()
    raise CapabilityUnavailable(
        ErrorCode.CAPABILITY_UNAVAILABLE,
        "Backend 'postgres' requires storage.postgres.dsn or PLANNER_PG_DSN / SKM_PG_DSN",
        details={"backend": "postgres"},
    )


def _pg_pepper(overrides: Mapping[str, Any]) -> bytes:
    if "auth.token_pepper" in overrides and overrides["auth.token_pepper"] is not None:
        raw = overrides["auth.token_pepper"]
        if isinstance(raw, bytes):
            pepper = raw
        elif isinstance(raw, str):
            pepper = raw.encode("utf-8")
        else:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                "auth.token_pepper must be str or bytes",
                details={"field": "auth.token_pepper"},
            )
        if len(pepper) < _MIN_PG_PEPPER_BYTES:
            raise ValidationFailed(
                ErrorCode.SCHEMA_INVALID,
                f"auth.token_pepper must be at least {_MIN_PG_PEPPER_BYTES} bytes",
                details={"field": "auth.token_pepper", "min_bytes": _MIN_PG_PEPPER_BYTES},
            )
        return pepper
    for env_key in ("PLANNER_TOKEN_PEPPER", "SKM_TOKEN_PEPPER"):
        env_val = os.environ.get(env_key)
        if env_val:
            pepper = env_val.encode("utf-8")
            if len(pepper) < _MIN_PG_PEPPER_BYTES:
                raise ValidationFailed(
                    ErrorCode.SCHEMA_INVALID,
                    f"{env_key} must be at least {_MIN_PG_PEPPER_BYTES} bytes",
                    details={
                        "field": "auth.token_pepper",
                        "env": env_key,
                        "min_bytes": _MIN_PG_PEPPER_BYTES,
                    },
                )
            return pepper
    raise ValidationFailed(
        ErrorCode.SCHEMA_INVALID,
        "Backend 'postgres' requires auth.token_pepper (>= 32 bytes) "
        "or PLANNER_TOKEN_PEPPER / SKM_TOKEN_PEPPER",
        details={"field": "auth.token_pepper", "min_bytes": _MIN_PG_PEPPER_BYTES},
    )


def _pg_instance_id(overrides: Mapping[str, Any]) -> UUID | None:
    raw = overrides.get("instance_id")
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except ValueError as exc:
        raise ValidationFailed(
            ErrorCode.CONFIG_INVALID,
            "Invalid instance_id override",
            details={"field": "instance_id"},
        ) from exc


def _str_override(overrides: Mapping[str, Any], key: str, default: str) -> str:
    raw = overrides.get(key)
    return raw.strip() if isinstance(raw, str) and raw.strip() else default


def _int_override(overrides: Mapping[str, Any], key: str, default: int) -> int:
    raw = overrides.get(key)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return default


def _path_override(overrides: Mapping[str, Any], key: str, env_val: str | None, default: Path) -> Path:
    raw = overrides.get(key)
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser().resolve()
    if env_val and env_val.strip():
        return Path(env_val.strip()).expanduser().resolve()
    return default


def _seed_pg_instance_scope(
    uow_factory: UnitOfWorkFactory,
    requested_instance_id: UUID | None,
    clock: Clock,
) -> UUID:
    meta = RequestMeta("bootstrap-instance-scope", Surface.BACKGROUND, None, clock.now())
    with uow_factory(meta, readonly=False) as uow:
        scopes = uow.repo(ScopeRegistry)
        try:
            existing = scopes.instance()
        except NotFound:
            target_id = requested_instance_id if requested_instance_id is not None else _DEFAULT_INSTANCE_ID
            scopes.create(
                ScopeId(target_id),
                ScopeKind.INSTANCE,
                parent=None,
                workspace_id=None,
            )
            uow.commit()
            return target_id
        if existing.kind is not ScopeKind.INSTANCE:
            raise Conflict(
                ErrorCode.ID_CONFLICT,
                "Resolved instance scope has unexpected kind",
                details={"scope_id": str(existing.id), "kind": existing.kind.value},
            )
        if requested_instance_id is not None and existing.id != ScopeId(requested_instance_id):
            raise Conflict(
                ErrorCode.ID_CONFLICT,
                "Requested instance_id does not match existing database instance scope",
                details={
                    "requested_instance_id": str(requested_instance_id),
                    "existing_instance_id": str(existing.id),
                },
            )
        return existing.id


def _build_postgres_app(  # noqa: PLR0915 -- explicit Postgres composition root
    *,
    disabled_modules: Iterable[str] = (),
    web_auth: WebAuthConfig | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
) -> App:
    from planner.adapters.blobs.local.store import LocalBlobStore
    from planner.adapters.postgres.artifacts.blob_coordination import bind_postgres_artifacts
    from planner.adapters.postgres.config_store import PostgresConfigStore
    from planner.adapters.postgres.core.audit import PostgresAuditLog
    from planner.adapters.postgres.core.connection import PgSettings, dsn_password
    from planner.adapters.postgres.core.events_store import PostgresEventWriter
    from planner.adapters.postgres.core.idempotency import PostgresIdempotencyStore
    from planner.adapters.postgres.core.pool import PoolHandle, create_pool
    from planner.adapters.postgres.core.schema_version import SchemaVersionReader
    from planner.adapters.postgres.core.sql_hygiene import discover_migrations
    from planner.adapters.postgres.events import EventListener
    from planner.adapters.postgres.uow import PostgresUnitOfWorkFactory

    overrides: dict[str, Any] = dict(settings_overrides or {})
    dsn = _pg_dsn(overrides)
    pepper = _pg_pepper(overrides)
    requested_instance_id = _pg_instance_id(overrides)

    effective_clock = SystemClock()
    effective_entropy = SystemEntropy()
    effective_ids = Uuid7Generator(effective_clock, effective_entropy)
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

    app_name = _str_override(overrides, "storage.postgres.application_name", "planner-control-plane")
    pool_min = _int_override(overrides, "storage.postgres.pool_min_size", 1)
    pool_max = _int_override(overrides, "storage.postgres.pool_max_size", 10)
    pool_timeout = float(_int_override(overrides, "storage.postgres.pool_timeout_seconds", 10))
    pg_settings = PgSettings(
        dsn=dsn,
        application_name=app_name,
        pool_min_size=pool_min,
        pool_max_size=pool_max,
        pool_timeout_seconds=pool_timeout,
    )
    pool = create_pool(pg_settings)
    coord_pool: PoolHandle | None = None
    try:
        state_dir = _path_override(
            overrides,
            "storage.state_dir",
            os.environ.get("PLANNER_STATE_DIR"),
            Path.home() / ".local" / "state" / "planner",
        )
        blobs_root = _path_override(
            overrides,
            "storage.blobs_root",
            os.environ.get("PLANNER_BLOBS_ROOT"),
            Path.home() / ".local" / "share" / "planner" / "blobs",
        )
        max_bytes = _int_override(overrides, "artifacts.upload.max_bytes", 104_857_600)
        min_free = _int_override(overrides, "artifacts.storage.min_free_bytes", 0)

        def _default_blob_store() -> BlobStore:
            locks = state_dir / "locks"
            locks.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(locks, 0o700)
            budget = StorageBudget(
                locks.resolve(strict=True),
                free_bytes=_free_bytes,
                identity=_storage_owner_id,
                owner_alive=_storage_owner_alive,
            )
            return LocalBlobStore(
                blobs_root,
                max_bytes=max_bytes,
                min_free_bytes=min_free,
                storage_budget=budget,
            )

        artifact_gateways, artifact_repos, coord_pool = bind_postgres_artifacts(
            dsn, app_name, pool_max, int(pool_timeout), None, _default_blob_store
        )
        effective_authorizer = RbacAuthorizer(effective_clock)
        factories: dict[type, Callable[[Any], object]] = {
            **postgres_repository_table(),
            **artifact_repos,
            IdempotencyStore: lambda conn: PostgresIdempotencyStore(conn, effective_ids),
            AuditLog: PostgresAuditLog,
            ConfigStore: PostgresConfigStore,
            PackConfigSource: lambda _conn: EmptyPackConfigSource(),
            Authorizer: lambda _conn: effective_authorizer,
        }
        writer = PostgresEventWriter(
            schemas=schemas,
            subscriptions=registry.subscription_index(),
            ids=effective_ids,
        )
        uow_factory = PostgresUnitOfWorkFactory(pool, factories, writer, effective_clock)
        instance_id = _seed_pg_instance_scope(uow_factory, requested_instance_id, effective_clock)

        pepper_gateway = StaticTokenPepper(pepper)
        gateways = GatewayTable(
            {TokenPepperSource: pepper_gateway, **artifact_gateways}, "control_plane_gateway"
        )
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
            backend="postgres",
            callbacks=upload_callbacks,
        )
        redactor = Redactor()
        redactor.register_secret(dsn)
        register_log_secret(dsn)
        if (pg_pw := dsn_password(dsn)) is not None:
            redactor.register_secret(pg_pw)
            register_log_secret(pg_pw)
        try:
            pepper_text = pepper.decode("utf-8")
        except UnicodeDecodeError:
            pepper_text = None
        if pepper_text:
            redactor.register_secret(pepper_text)
            register_log_secret(pepper_text)

        sql_dir = Path(__file__).resolve().parents[1] / "adapters" / "postgres" / "migrations" / "sql"
        migrations = discover_migrations(sql_dir)
        known_version = max((m.version for m in migrations), default=0)
        version_reader = SchemaVersionReader(known_version, files=migrations)

        def _pg_schema_check() -> ErrorCode | None:
            with pool.connection() as conn:
                conn.execute("SELECT 1")
                version_reader.require(conn)
            return None

        wakeups = EventListener(pg_settings)
        closers: tuple[Callable[[], None], ...] = (
            (wakeups.stop, coord_pool.close, pool.close)
            if coord_pool is not None
            else (wakeups.stop, pool.close)
        )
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
            closers=closers,
            authenticator=token_authenticator(uow_factory, pepper_gateway, effective_clock),
            web_auth=web_auth or WebAuthConfig(),
            clock=effective_clock,
            ids=effective_ids,
            redactor=redactor,
            event_wakeups=wakeups,
            disabled_modules=disabled,
            backend=None,
            schema_check=_pg_schema_check,
        )
    except BaseException:
        if coord_pool is not None:
            coord_pool.close()
        pool.close()
        raise


def build_app(
    *,
    backend: str = "memory",
    disabled_modules: Iterable[str] = (),
    web_auth: WebAuthConfig | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
) -> App:
    """High-level composition entrypoint supporting ``memory`` and ``postgres`` backends."""
    if backend == "memory":
        overrides = dict(settings_overrides or {})
        kwargs: dict[str, Any] = {"disabled_modules": disabled_modules, "web_auth": web_auth}
        if overrides.get("instance_id") is not None:
            kwargs["instance_id"] = _pg_instance_id(overrides) or _DEFAULT_INSTANCE_ID
        if (raw_pepper := overrides.get("auth.token_pepper")) is not None:
            kwargs["pepper"] = (
                raw_pepper if isinstance(raw_pepper, bytes) else str(raw_pepper).encode("utf-8")
            )
        return build_memory_app(**kwargs)
    if backend == "postgres":
        return _build_postgres_app(
            disabled_modules=disabled_modules,
            web_auth=web_auth,
            settings_overrides=settings_overrides,
        )
    raise CapabilityUnavailable(
        ErrorCode.CAPABILITY_UNAVAILABLE,
        f"Unsupported backend {backend!r}",
        details={"backend": backend},
    )
