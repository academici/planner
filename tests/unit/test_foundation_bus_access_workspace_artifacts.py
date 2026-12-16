"""Unit tests for planner foundation, application_bus, access, workspace, artifacts, and SQL hygiene."""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar, override
from uuid import UUID, uuid4

import pytest

from planner.adapters.blobs.local.store import LocalBlobStore
from planner.adapters.memory.access import REPOSITORIES as ACCESS_REPOSITORIES
from planner.adapters.memory.artifacts import REPOSITORIES as ARTIFACT_REPOSITORIES
from planner.adapters.memory.artifacts.repositories import artifacts_state
from planner.adapters.memory.config_store import MemoryConfigStore
from planner.adapters.memory.core import REPOSITORIES as CORE_REPOSITORIES
from planner.adapters.memory.settings import REPOSITORIES as SETTINGS_REPOSITORIES
from planner.adapters.memory.uow import InMemoryBackend, MemoryRepoFactories
from planner.adapters.memory.workspace import REPOSITORIES as WORKSPACE_REPOSITORIES
from planner.application_bus.bus import Bus, RetryPolicy
from planner.application_bus.context import CommandContext
from planner.application_bus.middleware import StoredScopeChain
from planner.application_bus.ports import OutboxStore
from planner.application_bus.registry import BusRegistry, CommandSpec, IdempotencyMode
from planner.kernel.actor import Actor, PrincipalKind, TokenGrant
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    PlannerError,
    Unauthenticated,
    ValidationFailed,
)
from planner.kernel.events import DomainEvent
from planner.kernel.gateways import GatewayTable
from planner.kernel.ids import (
    EventId,
    FileVersionId,
    PrincipalId,
    ProjectId,
    ScopeId,
    WorkspaceId,
)
from planner.kernel.json_types import JsonObject
from planner.kernel.module_manifest import ModuleManifest
from planner.kernel.ports_uow import Isolation, RequestMeta, Surface, UnitOfWork
from planner.kernel.scopes import ScopeKind, ScopeRef, ScopeRegistry
from planner.modules.access.application.authorizer import RbacAuthorizer
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import KNOWN_PERMISSIONS, ROLE_PERMISSIONS, Role
from planner.modules.access.domain.token import (
    ASSIGNMENT_PERMISSION_CEILING,
    ApiToken,
    TokenId,
    TokenKind,
    generate_secret,
    grant_of,
    hash_secret,
    new_assignment_token,
    revoke,
)
from planner.modules.access.ports import MembershipRepository, PrincipalRepository, TokenRepository
from planner.modules.artifacts import public as artifacts_public
from planner.modules.artifacts.domain.access_grant import GrantReason
from planner.modules.artifacts.domain.blob import ContentDigest
from planner.modules.artifacts.domain.classification import Classification
from planner.modules.artifacts.domain.content_safety import SafetyReport
from planner.modules.artifacts.domain.file import FileOrigin
from planner.modules.artifacts.domain.file_version import VersionSource
from planner.modules.artifacts.domain.staged_blob import StagedBlob, StagedBlobId
from planner.modules.artifacts.ports import StagedBlobRepository
from planner.modules.workspace.domain.project import Project, ProjectState
from planner.modules.workspace.domain.slug import Slug
from planner.modules.workspace.domain.workspace import Workspace, WorkspaceState
from planner.modules.workspace.ports import ProjectRepository, WorkspaceRepository
from planner.platform.config.keys import KeySpec, Level, SectionInfo
from planner.platform.config.layers import Contribution, Layer, LayerRef
from planner.platform.config.loader import ConfigLoader
from planner.platform.config.registry import SettingsRegistry
from planner.platform.config.secrets import SecretRef, SecretValue
from planner.platform.config.store import ConfigStore, EmptyPackConfigSource
from planner.platform.fs.storage_budget import StorageBudget, StorageOwnerIdentity
from planner.platform.jsonc.canonical import canonical_bytes
from planner.platform.jsonc.digest import digest_bytes
from planner.platform.logging.redaction import MASK, Redactor
from planner.platform.schema.registry import SchemaRegistry
from planner.platform.schema.validator import SchemaValidator
from planner.platform.system_ids import Uuid7Generator

_INSTANCE_ID = ScopeId(UUID("01910000-0000-7000-8000-000000000001"))


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self._now = current

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _StaticEntropy:
    def __init__(self, seed: int = 7) -> None:
        self._seed = seed

    def bytes(self, n: int) -> bytes:
        self._seed += 1
        return hashlib.sha256(f"{self._seed}:{n}".encode()).digest()[:n]


def _all_factories() -> MemoryRepoFactories:
    factories: dict[type, object] = {
        **CORE_REPOSITORIES,
        **ACCESS_REPOSITORIES,
        **SETTINGS_REPOSITORIES,
        **WORKSPACE_REPOSITORIES,
        **ARTIFACT_REPOSITORIES,
        ConfigStore: MemoryConfigStore,
    }
    return factories  # type: ignore[return-value]


def _make_local_store(tmp_path: Path, *, max_bytes: int = 1 << 20) -> LocalBlobStore:
    budget = StorageBudget(
        tmp_path / "ledger",
        free_bytes=lambda _p: 1 << 30,
        identity=lambda: StorageOwnerIdentity("boot-1", 1, "start-1"),
        owner_alive=lambda _id: True,
    )
    blob_root = tmp_path / "blobs"
    blob_root.mkdir(mode=0o700, exist_ok=True)
    return LocalBlobStore(blob_root, max_bytes=max_bytes, min_free_bytes=0, storage_budget=budget)


def _new_backend(
    tmp_path: Path,
    *,
    schemas: SchemaRegistry,
    subscriptions: dict[str, tuple[str, ...]],
    clock: _FakeClock,
    ids: Uuid7Generator,
    max_bytes: int = 1 << 20,
) -> tuple[InMemoryBackend, LocalBlobStore]:
    store = _make_local_store(tmp_path, max_bytes=max_bytes)
    backend = InMemoryBackend(
        factories=_all_factories(),
        schemas=schemas,
        subscriptions=subscriptions,
        ids=ids,
        clock=clock,
    )
    artifacts_state(backend.committed).store.bind(store)
    _seed_instance_scope(backend, clock)
    return backend, store


def _seed_instance_scope(backend: InMemoryBackend, clock: _FakeClock) -> ScopeId:
    meta = RequestMeta(
        request_id="seed-scopes",
        surface=Surface.CLI,
        idempotency_key=None,
        received_at=clock.now(),
    )
    with backend.uow_factory()(meta) as uow:
        scopes = uow.repo(ScopeRegistry)
        scopes.create(
            _INSTANCE_ID,
            ScopeKind.INSTANCE,
            parent=None,
            workspace_id=None,
        )
        uow.commit()
    return _INSTANCE_ID


_TOKEN_SEQ = [0]


def _make_principal_and_token(
    uow: UnitOfWork,
    *,
    principal_id: PrincipalId,
    kind: PrincipalKind,
    token_kind: TokenKind,
    scope_id: ScopeId | None,
    permissions: frozenset[str] | None,
    worker_token: TokenGrant | None = None,
    worker_expires_at: datetime | None = None,
    assignment_id: UUID | None = None,
    step_id: UUID | None = None,
    worker_id: UUID | None = None,
    now: datetime,
    pepper: bytes,
    create_principal: bool = True,
) -> tuple[Actor, ApiToken]:
    _TOKEN_SEQ[0] += 1
    principal = Principal(
        id=principal_id,
        kind=kind,
        display_name=f"{kind.value}-{token_kind.value}",
        state=PrincipalState.ACTIVE,
        row_version=1,
        created_at=now,
        created_by=None,
    )
    if create_principal:
        uow.repo(PrincipalRepository).add(principal)
    secret = generate_secret(_StaticEntropy(_TOKEN_SEQ[0] * 17).bytes)
    token_id = TokenId(uuid4())
    expires = now + timedelta(days=7)
    if token_kind is TokenKind.ASSIGNMENT:
        assert worker_token is not None
        assert scope_id is not None
        assert assignment_id is not None
        assert step_id is not None
        assert permissions is not None
        token = new_assignment_token(
            token_id=token_id,
            worker_token=worker_token,
            worker_expires_at=worker_expires_at,
            principal_id=principal_id,
            secret=secret,
            run_scope_id=scope_id,
            assignment_id=assignment_id,
            step_id=step_id,
            expires_at=expires,
            permissions=permissions,
            now=now,
            pepper=pepper,
        )
    else:
        token = ApiToken(
            id=token_id,
            principal_id=principal_id,
            kind=token_kind,
            name=f"{token_kind.value}-tok",
            prefix=secret.prefix,
            secret_hash=hash_secret(secret, pepper),
            scope_id=scope_id,
            permissions=permissions,
            expires_at=expires,
            created_at=now,
            created_by=principal_id,
            last_used_at=None,
            revoked_at=None,
            revoked_by=None,
            assignment_id=None,
            step_id=None,
            superseded_by=None,
            worker_id=worker_id,
        )
    uow.repo(TokenRepository).add(token)
    actor = Actor(
        principal_id=principal_id,
        kind=kind,
        display_name=principal.display_name,
        grant=grant_of(token),
    )
    return actor, token


def test_kernel_error_envelope_canonical_and_redaction() -> None:
    err = Conflict(ErrorCode.IDEMPOTENCY_KEY_REUSED, "same key different body", details={"key": "k1"})
    envelope = err.to_error_envelope()
    assert envelope["schema_version"] == "v1"
    assert envelope["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert envelope["category"] == "conflict"
    assert envelope["retryable"] is False

    raw = canonical_bytes({"b": 2, "a": 1})
    assert raw == b'{"a":1,"b":2}'
    assert digest_bytes(raw) == f"sha256:{hashlib.sha256(raw).hexdigest()}"

    redactor = Redactor()
    secret = SecretValue(SecretRef("env", "API_KEY"), "top-secret-value")
    redactor.register_secret(secret.reveal())
    assert "top-secret-value" not in repr(secret)
    masked = redactor.document({"token": secret.reveal(), "ok": "visible"})
    assert isinstance(masked, dict)
    assert masked["ok"] == "visible"
    assert masked["token"] == MASK


def test_config_and_secret_schema_validation_offline() -> None:
    cmd_urn = "urn:planner:test:command:secret-op:v1"
    res_urn = "urn:planner:test:result:secret-op:v1"
    schemas = SchemaRegistry.from_documents(
        {
            cmd_urn: {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["label"],
                "additionalProperties": False,
                "properties": {
                    "label": {"type": "string"},
                    "api_key": {"type": "string", "x-planner-secret": True},
                },
            },
            res_urn: {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["ok", "secret_token"],
                "additionalProperties": False,
                "properties": {
                    "ok": {"type": "boolean"},
                    "secret_token": {"type": "string", "x-planner-secret": True},
                },
            },
        },
    )
    validator = schemas.validator(res_urn)
    stripped = validator.without_secret_properties({"ok": True, "secret_token": "plain-secret"})
    assert stripped == {"ok": True}

    settings_reg = SettingsRegistry({}, {}, {}, {}, "0" * 64)
    invocation = Layer(
        ref=LayerRef(Level.INVOCATION, source="cli"),
        contributions={"missing.ignored": Contribution(LayerRef(Level.INVOCATION, source="cli"), "set", 1)},
    )
    assert settings_reg.keys() == ()
    assert invocation.ref.level is Level.INVOCATION


def _audit_settings_registry(schemas: SchemaRegistry) -> SettingsRegistry:
    spec = KeySpec.from_metadata(
        key="access.audit.record_allowed",
        section="access",
        owner="access",
        value_schema={"type": "boolean"},
        default=True,
        description="Record allowed commands in the audit log.",
        x_planner={
            "chain": "work",
            "levels": ["instance", "workspace"],
            "merge": "replace",
            "reload": "live",
            "override": True,
            "sensitivity": "public",
            "portable": True,
            "lockable": True,
            "nullable": False,
            "pack": False,
            "confirm": False,
            "ui": {"group": "audit", "order": 1, "widget": "toggle"},
        },
    )
    compiled = {
        spec.key: SchemaValidator(
            {"type": "boolean"}, schemas.dialect_free_registry(), dialect_free_inputs=True
        )
    }
    section = SectionInfo(
        id="access",
        owner="access",
        title="Access",
        schema_urn="urn:planner:access:settings:v1",
        view=object,
        validators=(),
        keys=(spec.key,),
    )
    return SettingsRegistry({spec.key: spec}, {"access": section}, {}, compiled, "0" * 64)


def _bus_test_schemas(cmd_urn: str, res_urn: str, evt_urn: str) -> SchemaRegistry:
    return SchemaRegistry.from_documents(
        {
            cmd_urn: {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["scope_id", "payload", "fail"],
                "additionalProperties": False,
                "properties": {
                    "scope_id": {"type": "string", "format": "uuid"},
                    "payload": {"type": "string"},
                    "fail": {"type": "boolean"},
                },
            },
            res_urn: {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["receipt_tag", "calls"],
                "additionalProperties": False,
                "properties": {
                    "receipt_tag": {"type": "string"},
                    "calls": {"type": "integer"},
                },
            },
            evt_urn: {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["workspace_id", "payload"],
                "additionalProperties": False,
                "properties": {
                    "workspace_id": {"type": "string", "format": "uuid"},
                    "payload": {"type": "string"},
                },
            },
        },
    )


def _verify_outbox_delivery(backend: InMemoryBackend, clock: _FakeClock, event_id: EventId) -> None:
    with backend.uow_factory()(RequestMeta("req-ob", Surface.CLI, None, clock.now())) as uow:
        uow.outbox.enqueue(event_id, "hook:endpoint-1")
        uow.commit()
    with backend.uow_factory()(RequestMeta("req-ob-claim", Surface.CLI, None, clock.now())) as uow:
        outbox_repo = uow.repo(OutboxStore)
        claimed = outbox_repo.claim(
            destination="hook:endpoint-1",
            relay_id="worker-1",
            now=clock.now(),
            limit=10,
            visibility_timeout=timedelta(seconds=30),
        )
        assert len(claimed) == 1
        row_id = claimed[0].id
        assert outbox_repo.mark_failed(
            row_id, relay_id="worker-1", error="timeout", next_at=clock.now(), dead=False
        )
        claimed2 = outbox_repo.claim(
            destination="hook:endpoint-1",
            relay_id="worker-1",
            now=clock.now(),
            limit=10,
            visibility_timeout=timedelta(seconds=30),
        )
        assert len(claimed2) == 1
        assert outbox_repo.mark_delivered(row_id, at=clock.now(), relay_id="worker-1")
        uow.commit()


def test_application_bus_uow_idempotency_and_outbox(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
    entropy = _StaticEntropy()
    ids = Uuid7Generator(clock, entropy)

    cmd_urn = "urn:planner:test:command:emit-item:v1"
    res_urn = "urn:planner:test:result:emit-item:v1"
    evt_urn = "urn:planner:test:event:item-emitted:v1"
    schemas = _bus_test_schemas(cmd_urn, res_urn, evt_urn)

    @dataclass(frozen=True, slots=True)
    class ItemEmitted(DomainEvent):
        event_type: ClassVar[str] = evt_urn
        schema_version: ClassVar[int] = 1
        stream_kind: ClassVar[str] = "workspace"

        workspace_id: WorkspaceId
        item_label: str

        @override
        def scope_workspace_id(self) -> WorkspaceId:
            return self.workspace_id

        @override
        def stream_id(self) -> UUID:
            return self.workspace_id

        @override
        def payload(self) -> JsonObject:
            return {"workspace_id": str(self.workspace_id), "payload": self.item_label}

    @dataclass(frozen=True, slots=True)
    class EmitItemCmd:
        SCHEMA_URN: ClassVar[str] = cmd_urn
        scope_id: str
        payload: str
        fail: bool = False

        def to_json(self) -> JsonObject:
            return {"scope_id": self.scope_id, "payload": self.payload, "fail": self.fail}

        @classmethod
        def from_json(cls, data: JsonObject) -> EmitItemCmd:
            return cls(scope_id=str(data["scope_id"]), payload=str(data["payload"]), fail=bool(data["fail"]))

    @dataclass(frozen=True, slots=True)
    class EmitItemResult:
        SCHEMA_URN: ClassVar[str] = res_urn
        receipt_tag: str
        calls: int

        def to_json(self) -> JsonObject:
            return {"receipt_tag": self.receipt_tag, "calls": self.calls}

        @classmethod
        def from_json(cls, data: JsonObject) -> EmitItemResult:
            calls_val = data["calls"]
            assert isinstance(calls_val, int)
            return cls(receipt_tag=str(data["receipt_tag"]), calls=calls_val)

    handler_calls: list[str] = []

    def handle_emit(cmd: EmitItemCmd, ctx: CommandContext, uow: UnitOfWork) -> EmitItemResult:
        handler_calls.append(cmd.payload)
        ws_ref = WorkspaceId(UUID(cmd.scope_id))
        ws_repo = uow.repo(WorkspaceRepository)
        if cmd.fail:
            rb_ws = WorkspaceId(ctx.ids.new_id())
            ws_repo.add(Workspace(rb_ws, Slug("rb"), "rb", WorkspaceState.ACTIVE, 1, ctx.clock.now()))
            raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "intentional rollback")
        uow.record(ItemEmitted(workspace_id=ws_ref, item_label=cmd.payload))
        return EmitItemResult(receipt_tag=f"ok:{cmd.payload}", calls=len(handler_calls))

    spec = CommandSpec(
        name="test.emit_item",
        dto=EmitItemCmd,
        result=EmitItemResult,
        handler=handle_emit,
        permission="file.write",
        allowed_kinds=frozenset({PrincipalKind.HUMAN}),
        scope_of=lambda cmd: ScopeRef(ScopeKind.WORKSPACE, ScopeId(UUID(cmd.scope_id))),
        idempotency=IdempotencyMode.REQUIRED,
        isolation=Isolation.SERIALIZABLE,
        audit=True,
    )
    manifest = ModuleManifest(
        id="test",
        depends_on=(),
        optional=False,
        db_schema="planner_core",
        settings_sections=(),
        permissions=frozenset(),
        repository_ports=(),
        gateway_ports=(),
        commands=(spec,),
        queries=(),
        subscribers=(),
        host_operations=(),
        events=(ItemEmitted,),
    )
    backend, _ = _new_backend(
        tmp_path,
        schemas=schemas,
        subscriptions={evt_urn: ("test.sub",)},
        clock=clock,
        ids=ids,
    )
    ws_id = WorkspaceId(ids.new_id())
    owner_id = PrincipalId(ids.new_id())
    with backend.uow_factory()(RequestMeta("seed-ws", Surface.CLI, None, clock.now())) as uow:
        uow.repo(ScopeRegistry).create(
            ScopeId(ws_id), ScopeKind.WORKSPACE, parent=_INSTANCE_ID, workspace_id=ws_id
        )
        uow.repo(WorkspaceRepository).add(
            Workspace(ws_id, Slug("ws-main"), "ws-main", WorkspaceState.ACTIVE, 1, clock.now())
        )
        owner_actor, _ = _make_principal_and_token(
            uow,
            principal_id=owner_id,
            kind=PrincipalKind.HUMAN,
            token_kind=TokenKind.PERSONAL,
            scope_id=None,
            permissions=None,
            now=clock.now(),
            pepper=b"p" * 32,
        )
        uow.repo(MembershipRepository).upsert(
            Membership(_INSTANCE_ID, owner_id, Role.OWNER, None, clock.now())
        )
        uow.commit()

    registry = BusRegistry.build(
        (manifest,), schemas=schemas, permission_catalog=KNOWN_PERMISSIONS, disabled_modules=frozenset()
    )
    bus = Bus(
        registry=registry,
        schemas=schemas,
        uow_factory=backend.uow_factory(),
        authorizer=RbacAuthorizer(clock),
        scopes=StoredScopeChain(),
        config=ConfigLoader(_audit_settings_registry(schemas), EmptyPackConfigSource()),
        clock=clock,
        ids=ids,
        entropy=entropy,
        gateways=GatewayTable(entries={}, kind="control_plane_gateway"),
        retry=RetryPolicy(max_attempts=1),
        idempotency_ttl=timedelta(hours=1),
    )

    with pytest.raises(ValidationFailed):
        bus.dispatch(
            EmitItemCmd(scope_id=str(ws_id), payload="rolled-back", fail=True),
            actor=owner_actor,
            meta=RequestMeta("req-rb", Surface.API, "idem-rb", clock.now()),
        )
    assert backend.committed.core.events == []
    assert backend.committed.core.outbox == {}
    assert backend.peak_active == 1

    res1, replayed1 = bus.dispatch_with_meta(
        EmitItemCmd(scope_id=str(ws_id), payload="alpha", fail=False),
        actor=owner_actor,
        meta=RequestMeta("req-1", Surface.API, "idem-1", clock.now()),
    )
    assert not replayed1
    assert res1 == EmitItemResult(receipt_tag="ok:alpha", calls=2)
    assert len(backend.committed.core.events) == 1
    assert len(backend.committed.core.outbox) == 2
    assert len(backend.committed.core.audit) == 1

    res2, replayed2 = bus.dispatch_with_meta(
        EmitItemCmd(scope_id=str(ws_id), payload="alpha", fail=False),
        actor=owner_actor,
        meta=RequestMeta("req-2", Surface.API, "idem-1", clock.now()),
    )
    assert replayed2
    assert res2 == res1
    assert len(handler_calls) == 2

    with pytest.raises(Conflict) as exc_info:
        bus.dispatch_with_meta(
            EmitItemCmd(scope_id=str(ws_id), payload="beta", fail=False),
            actor=owner_actor,
            meta=RequestMeta("req-3", Surface.API, "idem-1", clock.now()),
        )
    assert exc_info.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED

    _verify_outbox_delivery(backend, clock, backend.committed.core.events[0].id)


def test_access_separates_user_worker_and_assignment_scopes(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
    ids = Uuid7Generator(clock, _StaticEntropy())
    backend, _ = _new_backend(
        tmp_path,
        schemas=SchemaRegistry.from_documents({}),
        subscriptions={},
        clock=clock,
        ids=ids,
    )

    ws1, ws2, proj1 = WorkspaceId(ids.new_id()), WorkspaceId(ids.new_id()), ProjectId(ids.new_id())
    pepper = b"k" * 32
    user_id, worker_id, assign_id = PrincipalId(ids.new_id()), PrincipalId(ids.new_id()), uuid4()

    with backend.uow_factory()(RequestMeta("seed-access", Surface.CLI, None, clock.now())) as uow:
        scopes = uow.repo(ScopeRegistry)
        scopes.create(ScopeId(ws1), ScopeKind.WORKSPACE, parent=_INSTANCE_ID, workspace_id=ws1)
        scopes.create(ScopeId(ws2), ScopeKind.WORKSPACE, parent=_INSTANCE_ID, workspace_id=ws2)
        scopes.create(ScopeId(proj1), ScopeKind.PROJECT, parent=ScopeId(ws1), workspace_id=ws1)

        user_actor, user_tok = _make_principal_and_token(
            uow,
            principal_id=user_id,
            kind=PrincipalKind.HUMAN,
            token_kind=TokenKind.PERSONAL,
            scope_id=ScopeId(ws1),
            permissions=frozenset({"project.read", "file.read"}),
            now=clock.now(),
            pepper=pepper,
        )
        worker_actor, worker_tok = _make_principal_and_token(
            uow,
            principal_id=worker_id,
            kind=PrincipalKind.WORKER,
            token_kind=TokenKind.WORKER,
            scope_id=ScopeId(ws1),
            permissions=frozenset({"worker.claim", "file.read"}),
            worker_id=worker_id,
            now=clock.now(),
            pepper=pepper,
        )
        granted_perm = sorted(ROLE_PERMISSIONS[Role.WORKER] & ASSIGNMENT_PERMISSION_CEILING & {"file.read"})[
            0
        ]
        assign_actor, _ = _make_principal_and_token(
            uow,
            principal_id=worker_id,
            kind=PrincipalKind.WORKER,
            token_kind=TokenKind.ASSIGNMENT,
            scope_id=ScopeId(proj1),
            permissions=frozenset({granted_perm, "worker.claim"}),
            worker_token=worker_actor.grant,
            worker_expires_at=worker_tok.expires_at,
            assignment_id=assign_id,
            step_id=uuid4(),
            now=clock.now(),
            pepper=pepper,
            create_principal=False,
        )
        uow.repo(MembershipRepository).upsert(
            Membership(ScopeId(ws1), user_id, Role.MEMBER, None, clock.now())
        )
        uow.repo(MembershipRepository).upsert(
            Membership(ScopeId(ws1), worker_id, Role.WORKER, None, clock.now())
        )
        uow.commit()

    authorizer = RbacAuthorizer(clock)
    with backend.uow_factory()(
        RequestMeta("auth-check", Surface.API, None, clock.now()), readonly=True
    ) as uow:
        scopes = uow.repo(ScopeRegistry)
        chain_ws1 = scopes.ancestors(ScopeId(ws1))
        chain_proj1 = scopes.ancestors(ScopeId(proj1))
        chain_ws2 = scopes.ancestors(ScopeId(ws2))

        assert authorizer.authorize(uow, user_actor, "project.read", chain_proj1).allowed
        assert not authorizer.authorize(uow, user_actor, "project.manage", chain_proj1).allowed
        assert not authorizer.authorize(uow, user_actor, "project.read", chain_ws2).allowed

        assert authorizer.authorize(uow, worker_actor, "worker.claim", chain_ws1).allowed
        assert not authorizer.authorize(uow, worker_actor, "project.manage", chain_ws1).allowed
        assert not authorizer.authorize(uow, worker_actor, "worker.claim", chain_ws2).allowed

        assert authorizer.authorize(uow, assign_actor, granted_perm, chain_proj1).allowed
        denied_parent = authorizer.authorize(uow, assign_actor, granted_perm, chain_ws1)
        assert not denied_parent.allowed
        assert denied_parent.reason_code == "TOKEN_SCOPE"
        assert not authorizer.authorize(uow, assign_actor, "worker.claim", chain_proj1).allowed

    with backend.uow_factory()(RequestMeta("revoke-user", Surface.API, None, clock.now())) as uow:
        uow.repo(TokenRepository).save(revoke(user_tok, user_id, clock.now()))
        uow.commit()

    with backend.uow_factory()(
        RequestMeta("auth-after-revoke", Surface.API, None, clock.now()), readonly=True
    ) as uow:
        chain_proj1 = uow.repo(ScopeRegistry).ancestors(ScopeId(proj1))
        with pytest.raises(Unauthenticated):
            authorizer.authorize(uow, user_actor, "project.read", chain_proj1)


def test_artifacts_sha256_verification_in_local_blob_store(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
    ids = Uuid7Generator(clock, _StaticEntropy())
    store = _make_local_store(tmp_path, max_bytes=4096)

    ws1, ws2 = WorkspaceId(ids.new_id()), WorkspaceId(ids.new_id())
    content = b"identical-artifact-payload\n"
    wrong_digest = f"sha256:{'0' * 64}"

    bad_handle = store.stage(ws1, [content])
    assert bad_handle.digest == digest_bytes(content)
    with pytest.raises(ValidationFailed) as mismatch_err:
        store.promote(bad_handle, expected_digest=wrong_digest)
    assert mismatch_err.value.code is ErrorCode.BLOB_DIGEST_MISMATCH

    h1 = store.stage(ws1, [content])
    loc1 = store.promote(h1, expected_digest=h1.digest)
    assert store.verify(loc1, h1.digest)
    assert not store.verify(loc1, wrong_digest)

    h2 = store.stage(ws2, [content])
    loc2 = store.promote(h2, expected_digest=h2.digest)
    assert loc1["storage_key"] != loc2["storage_key"]


def test_artifacts_cross_workspace_consume_and_grant_forbidden(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
    ids = Uuid7Generator(clock, _StaticEntropy())
    schemas = SchemaRegistry.from_documents(
        {
            "urn:planner:artifacts:event:file-added:v1": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
            },
            "urn:planner:artifacts:event:file-version-added:v1": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
            },
        }
    )
    backend, store = _new_backend(
        tmp_path,
        schemas=schemas,
        subscriptions={},
        clock=clock,
        ids=ids,
        max_bytes=4096,
    )
    ws1, ws2 = WorkspaceId(ids.new_id()), WorkspaceId(ids.new_id())
    proj1, proj2 = ProjectId(ids.new_id()), ProjectId(ids.new_id())
    worker_id, owner_id = PrincipalId(ids.new_id()), PrincipalId(ids.new_id())

    content = b"identical-artifact-payload\n"
    h1 = store.stage(ws1, [content])
    loc1 = store.promote(h1, expected_digest=h1.digest)
    h2 = store.stage(ws2, [content])
    loc2 = store.promote(h2, expected_digest=h2.digest)

    with backend.uow_factory()(RequestMeta("seed-artifacts", Surface.CLI, None, clock.now())) as uow:
        scopes = uow.repo(ScopeRegistry)
        scopes.create(ScopeId(ws1), ScopeKind.WORKSPACE, parent=_INSTANCE_ID, workspace_id=ws1)
        scopes.create(ScopeId(ws2), ScopeKind.WORKSPACE, parent=_INSTANCE_ID, workspace_id=ws2)
        scopes.create(ScopeId(proj1), ScopeKind.PROJECT, parent=ScopeId(ws1), workspace_id=ws1)
        scopes.create(ScopeId(proj2), ScopeKind.PROJECT, parent=ScopeId(ws2), workspace_id=ws2)
        for ws, label in ((ws1, "ws1"), (ws2, "ws2")):
            uow.repo(WorkspaceRepository).add(
                Workspace(ws, Slug(label), label, WorkspaceState.ACTIVE, 1, clock.now())
            )
        for p, ws, slug in ((proj1, ws1, "p1"), (proj2, ws2, "p2")):
            uow.repo(ProjectRepository).add(
                Project(p, ws, Slug(slug), slug, "", ProjectState.ACTIVE, 1, clock.now())
            )
        worker_actor, _ = _make_principal_and_token(
            uow,
            principal_id=worker_id,
            kind=PrincipalKind.WORKER,
            token_kind=TokenKind.WORKER,
            scope_id=ScopeId(ws1),
            permissions=frozenset({"file.read"}),
            worker_id=worker_id,
            now=clock.now(),
            pepper=b"a" * 32,
        )
        uow.repo(MembershipRepository).upsert(
            Membership(ScopeId(ws1), worker_id, Role.WORKER, None, clock.now())
        )
        uow.repo(MembershipRepository).upsert(
            Membership(ScopeId(ws2), worker_id, Role.WORKER, None, clock.now())
        )
        uow.commit()

    v1_id, v2_id = _register_pair_and_verify_grants(
        backend=backend,
        clock=clock,
        ids=ids,
        ws1=ws1,
        ws2=ws2,
        proj1=proj1,
        proj2=proj2,
        h1_digest=h1.digest,
        h1_size=h1.size_bytes,
        loc1=loc1,
        h2_digest=h2.digest,
        h2_size=h2.size_bytes,
        loc2=loc2,
        owner_id=owner_id,
        worker_id=worker_id,
    )

    with backend.uow_factory()(
        RequestMeta("read-check", Surface.API, None, clock.now()), readonly=True
    ) as uow:
        artifacts_public.require_version_read(uow, worker_actor, clock, v1_id)
        with pytest.raises(Forbidden) as cross_ws_read:
            artifacts_public.require_version_read(uow, worker_actor, clock, v2_id)
        assert cross_ws_read.value.details.get("reason_code") == "TOKEN_SCOPE"

        # Even inside the same workspace with identical bytes, a version without a grant is refused
        h_dup = store.stage(ws1, [content])
        loc_dup = store.promote(h_dup, expected_digest=h_dup.digest)
    v3_id = _register_ungranted_version(
        backend=backend,
        clock=clock,
        ids=ids,
        ws1=ws1,
        proj1=proj1,
        digest=h_dup.digest,
        size=h_dup.size_bytes,
        loc=loc_dup,
        owner_id=owner_id,
    )
    with backend.uow_factory()(
        RequestMeta("read-check-same-ws", Surface.API, None, clock.now()), readonly=True
    ) as uow:
        with pytest.raises(Forbidden) as no_grant:
            artifacts_public.require_version_read(uow, worker_actor, clock, v3_id)
        assert no_grant.value.details.get("reason") == "no_active_grant"


def _register_pair_and_verify_grants(
    *,
    backend: InMemoryBackend,
    clock: _FakeClock,
    ids: Uuid7Generator,
    ws1: WorkspaceId,
    ws2: WorkspaceId,
    proj1: ProjectId,
    proj2: ProjectId,
    h1_digest: str,
    h1_size: int,
    loc1: JsonObject,
    h2_digest: str,
    h2_size: int,
    loc2: JsonObject,
    owner_id: PrincipalId,
    worker_id: PrincipalId,
) -> tuple[FileVersionId, FileVersionId]:
    with backend.uow_factory()(RequestMeta("reg-files", Surface.CLI, None, clock.now())) as uow:
        sb1_id, sb2_id = StagedBlobId(ids.new_id()), StagedBlobId(ids.new_id())
        sb_repo = uow.repo(StagedBlobRepository)
        for sb_id, ws, dig, sz, loc in (
            (sb1_id, ws1, h1_digest, h1_size, loc1),
            (sb2_id, ws2, h2_digest, h2_size, loc2),
        ):
            sb_repo.add(
                StagedBlob(
                    id=sb_id,
                    workspace_id=ws,
                    digest=ContentDigest(dig),
                    size_bytes=sz,
                    media_type="text/plain",
                    detected_media_type="text/plain",
                    backend_id=str(loc["backend_id"]),
                    storage_key=str(loc["storage_key"]),
                    created_by=owner_id,
                    created_at=clock.now(),
                    expires_at=clock.now() + timedelta(hours=1),
                    consumed_at=None,
                    consumed_request_id=None,
                )
            )
        ref1: JsonObject = {
            "staged_blob_id": str(sb1_id),
            "workspace_id": str(ws1),
            "digest": h1_digest,
            "size": h1_size,
        }
        ref2: JsonObject = {
            "staged_blob_id": str(sb2_id),
            "workspace_id": str(ws2),
            "digest": h2_digest,
            "size": h2_size,
        }

        with pytest.raises(Forbidden) as cross_consume:
            artifacts_public.consume_staged_blob(
                uow, ref=ref1, workspace_id=ws2, request_id="cross", now=clock.now()
            )
        assert cross_consume.value.code is ErrorCode.FORBIDDEN

        consumed1 = artifacts_public.consume_staged_blob(
            uow, ref=ref1, workspace_id=ws1, request_id="ok-1", now=clock.now()
        )
        consumed2 = artifacts_public.consume_staged_blob(
            uow, ref=ref2, workspace_id=ws2, request_id="ok-2", now=clock.now()
        )
        src = VersionSource(kind="upload", ref=None, captured_at=None)
        safety = SafetyReport(findings=(), acknowledged=(), binary=False)
        fv_ref1 = artifacts_public.register_file_version(
            uow,
            workspace_id=ws1,
            project_id=proj1,
            title="f1",
            origin=FileOrigin.UPLOAD,
            staged=consumed1,
            original_filename="f1.txt",
            media_type="text/plain",
            source=src,
            classification=Classification.INTERNAL,
            safety=safety,
            created_by=owner_id,
            ids=ids,
            now=clock.now(),
        )
        fv_ref2 = artifacts_public.register_file_version(
            uow,
            workspace_id=ws2,
            project_id=proj2,
            title="f2",
            origin=FileOrigin.UPLOAD,
            staged=consumed2,
            original_filename="f2.txt",
            media_type="text/plain",
            source=src,
            classification=Classification.INTERNAL,
            safety=safety,
            created_by=owner_id,
            ids=ids,
            now=clock.now(),
        )
        v1_id = FileVersionId(UUID(str(fv_ref1["file_version_id"])))
        v2_id = FileVersionId(UUID(str(fv_ref2["file_version_id"])))

        with pytest.raises(Forbidden) as mixed_grant:
            artifacts_public.grant_access(
                uow,
                principal_id=worker_id,
                version_ids=(v1_id, v2_id),
                reason=GrantReason.ASSIGNMENT,
                ref=str(uuid4()),
                expires_at=clock.now() + timedelta(hours=1),
                ids=ids,
                now=clock.now(),
            )
        assert mixed_grant.value.details.get("reason") == "other_workspace"

        with pytest.raises(Forbidden) as mismatch_ws_grant:
            artifacts_public.grant_access(
                uow,
                principal_id=worker_id,
                version_ids=(v1_id,),
                reason=GrantReason.ASSIGNMENT,
                ref=str(uuid4()),
                expires_at=clock.now() + timedelta(hours=1),
                ids=ids,
                now=clock.now(),
                workspace_id=ws2,
            )
        assert mismatch_ws_grant.value.details.get("reason") == "other_workspace"

        added = artifacts_public.grant_access(
            uow,
            principal_id=worker_id,
            version_ids=(v1_id,),
            reason=GrantReason.ASSIGNMENT,
            ref=str(uuid4()),
            expires_at=clock.now() + timedelta(hours=1),
            ids=ids,
            now=clock.now(),
            workspace_id=ws1,
        )
        assert added == 1
        uow.commit()
    return v1_id, v2_id


def _register_ungranted_version(
    *,
    backend: InMemoryBackend,
    clock: _FakeClock,
    ids: Uuid7Generator,
    ws1: WorkspaceId,
    proj1: ProjectId,
    digest: str,
    size: int,
    loc: JsonObject,
    owner_id: PrincipalId,
) -> FileVersionId:
    with backend.uow_factory()(RequestMeta("reg-ungranted", Surface.CLI, None, clock.now())) as uow:
        sb_id = StagedBlobId(ids.new_id())
        uow.repo(StagedBlobRepository).add(
            StagedBlob(
                id=sb_id,
                workspace_id=ws1,
                digest=ContentDigest(digest),
                size_bytes=size,
                media_type="text/plain",
                detected_media_type="text/plain",
                backend_id=str(loc["backend_id"]),
                storage_key=str(loc["storage_key"]),
                created_by=owner_id,
                created_at=clock.now(),
                expires_at=clock.now() + timedelta(hours=1),
                consumed_at=None,
                consumed_request_id=None,
            )
        )
        consumed = artifacts_public.consume_staged_blob(
            uow,
            ref={"staged_blob_id": str(sb_id), "workspace_id": str(ws1), "digest": digest, "size": size},
            workspace_id=ws1,
            request_id="ok-dup",
            now=clock.now(),
        )
        fv_ref = artifacts_public.register_file_version(
            uow,
            workspace_id=ws1,
            project_id=proj1,
            title="f-ungranted",
            origin=FileOrigin.UPLOAD,
            staged=consumed,
            original_filename="dup.txt",
            media_type="text/plain",
            source=VersionSource(kind="upload", ref=None, captured_at=None),
            classification=Classification.INTERNAL,
            safety=SafetyReport(findings=(), acknowledged=(), binary=False),
            created_by=owner_id,
            ids=ids,
            now=clock.now(),
        )
        uow.commit()
    return FileVersionId(UUID(str(fv_ref["file_version_id"])))


def test_check_sql_offline_hygiene_accepts_baseline_and_rejects_unsafe_ddl() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("check_sql", repo_root / "tools" / "check_sql.py")
    assert spec is not None
    assert spec.loader is not None
    check_sql = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_sql)

    baseline = (
        repo_root
        / "src"
        / "planner"
        / "adapters"
        / "postgres"
        / "migrations"
        / "sql"
        / "0001_planner_baseline.sql"
    )
    assert baseline.is_file()
    sql_text = baseline.read_text(encoding="utf-8")
    check_sql.check_migration_sql(sql_text, file=baseline.name)
    assert check_sql.check(baseline.parent) == 1

    with pytest.raises((PlannerError, ValueError)):
        check_sql.check_migration_sql(
            "BEGIN;\nCREATE INDEX CONCURRENTLY idx_bad ON planner_core.events(id);\nCOMMIT;\n",
            file=baseline.name,
        )


def test_error_envelope_normalizes_non_scalar_details_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    import planner.kernel._ai_core as ai_core_bridge

    cases = [
        NotFound(
            ErrorCode.NOT_FOUND,
            "file version not found",
            details={"kind": "file_version", "ids": ["01910000-0000-7000-8000-000000000001"]},
        ),
        ValidationFailed(
            ErrorCode.SCHEMA_INVALID,
            "non-finite number is not JSON",
            details={"path": ["a", 0], "ratio": 1.5, "nested": {"k": "v"}, "big": 1 << 70},
        ),
        Forbidden(ErrorCode.FORBIDDEN, ""),
        Forbidden(
            ErrorCode.FORBIDDEN,
            "x" * 1200,
            details={"k" * 80: "val", "": "empty_key"},
        ),
    ]

    online_envelopes = [err.to_error_envelope() for err in cases]
    for env in online_envelopes:
        assert 1 <= len(str(env["message"])) <= 1000
        details = env.get("details")
        if details is not None:
            assert isinstance(details, dict)
            for key, value in details.items():
                assert 1 <= len(key) <= 64
                assert value is None or isinstance(value, (bool, int, str))

    assert online_envelopes[0]["details"] == {
        "kind": "file_version",
        "ids": '["01910000-0000-7000-8000-000000000001"]',
    }
    assert online_envelopes[1]["details"] == {
        "path": '["a",0]',
        "ratio": "1.5",
        "nested": '{"k":"v"}',
        "big": str(1 << 70),
    }
    assert online_envelopes[2]["message"] == "FORBIDDEN"

    contracts = ai_core_bridge.contracts_module()
    if contracts is not None:
        envelope_cls = contracts.ErrorEnvelope
        for env in online_envelopes:
            assert envelope_cls.from_dict(env).to_dict() == env

    monkeypatch.setattr(ai_core_bridge, "contracts_module", lambda: None)
    offline_envelopes = [err.to_error_envelope() for err in cases]
    assert offline_envelopes == online_envelopes


def test_postgres_schema_version_and_packaged_baseline() -> None:
    from planner.adapters.postgres.core.sql_hygiene import (
        BASELINE_EPOCH,
        BASELINE_VERSION,
        discover_migrations,
        packaged_baseline,
    )

    files = discover_migrations()
    assert len(files) >= 1
    assert files[0].version == BASELINE_VERSION
    assert files[0].filename == "0001_planner_baseline.sql"
    epoch, chain_sha = packaged_baseline(files)
    assert epoch == BASELINE_EPOCH
    assert len(chain_sha) == 64

    schema_version_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "planner"
        / "adapters"
        / "postgres"
        / "core"
        / "schema_version.py"
    )
    tree = ast.parse(schema_version_path.read_text(encoding="utf-8"), filename=str(schema_version_path))
    imported_modules = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert "planner.adapters.postgres.migrations.runner" not in imported_modules

    if importlib.util.find_spec("psycopg") is not None:
        mod = importlib.import_module("planner.adapters.postgres.core.schema_version")
        reader = mod.SchemaVersionReader(1)
        assert reader.classify(1) is mod.SchemaCompatibility.COMPATIBLE


def test_bootstrap_accepts_planner_env_vars_and_profiles(tmp_path: Path) -> None:
    from planner.platform.config.bootstrap import (
        BOOTSTRAP_URN,
        configure_bootstrap,
        load_bootstrap,
        read_bootstrap_document,
    )
    from planner.platform.config.sources.bootstrap import NewProfile, ProfileCatalog, add_profile

    source, doc = read_bootstrap_document(
        None, {"PLANNER_DATABASE_URL": "postgresql://localhost/planner"}, tmp_path
    )
    assert source == "env"
    assert doc == {"schema": BOOTSTRAP_URN, "access": {"mode": "embedded"}}

    cfg = load_bootstrap(
        None,
        {
            "PLANNER_DATABASE_URL": "postgresql://localhost/planner",
            "PLANNER_INSTANCE_ID": str(uuid4()),
            "PLANNER_STATE_DIR": str(tmp_path / "state"),
        },
        tmp_path,
    )
    assert cfg.database_url == "postgresql://localhost/planner"
    assert cfg.state_dir == (tmp_path / "state").absolute()

    api_source, api_doc = read_bootstrap_document(
        None, {"PLANNER_API_ENDPOINT": "https://planner.example.com/api/v1"}, tmp_path
    )
    assert api_source == "env"
    assert api_doc == {"schema": BOOTSTRAP_URN, "access": {"mode": "http"}}

    bootstrap_toml = tmp_path / "bootstrap.toml"
    dev_id = uuid4()
    staging_id = uuid4()
    add_profile(
        bootstrap_toml,
        NewProfile(
            name="dev", instance_id=dev_id, mode="embedded", database_url=None, endpoint=None, credential=None
        ),
        home=tmp_path,
    )
    add_profile(
        bootstrap_toml,
        NewProfile(
            name="staging",
            instance_id=staging_id,
            mode="http",
            database_url=None,
            endpoint="https://staging.example.com/api/v1",
            credential="secret://env/PLANNER_API_TOKEN",
        ),
        home=tmp_path,
    )
    toml_text = bootstrap_toml.read_text(encoding="utf-8")
    assert "secret://env/PLANNER_DATABASE_URL" in toml_text
    assert "SKM_DATABASE_URL" not in toml_text

    env = {
        "PLANNER_INSTANCE": "staging",
        "PLANNER_API_TOKEN": "planner-live-token",
    }
    catalog = ProfileCatalog.read(str(bootstrap_toml), env, tmp_path)
    assert catalog.select(None, tmp_path) == "staging"
    selected_cfg = configure_bootstrap(catalog.source, catalog.document, env, tmp_path)
    assert selected_cfg.instance_profile == "staging"
    assert selected_cfg.instance_id == staging_id
    assert selected_cfg.api_endpoint == "https://staging.example.com/api/v1"
    assert selected_cfg.api_credential == "planner-live-token"


def test_memory_uow_clones_mappingproxy_after_pin_resource_and_savepoint() -> None:
    """Blocker #3 regression: UoW snapshot cloning must safely copy MappingProxyType after pin_resource()."""
    from types import MappingProxyType

    from planner.bootstrap import build_memory_app
    from planner.modules.extensions.public import (
        ResourceKind,
        SemVer,
        list_pinned_resources,
        pin_resource,
    )

    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    app = build_memory_app()
    ws_id = WorkspaceId(app.ids.new_id())
    proj_id = ProjectId(app.ids.new_id())
    actor_id = PrincipalId(app.ids.new_id())
    digest_v1 = "sha256:" + ("1" * 64)
    digest_v2 = "sha256:" + ("2" * 64)
    digest_tmp = "sha256:" + ("3" * 64)

    with app.uow_factory(RequestMeta("pin-v1", Surface.TEST, None, now), readonly=False) as uow:
        scopes = uow.repo(ScopeRegistry)
        scopes.create(
            ScopeId(ws_id), ScopeKind.WORKSPACE, parent=ScopeId(app.instance_id), workspace_id=ws_id
        )
        scopes.create(ScopeId(proj_id), ScopeKind.PROJECT, parent=ScopeId(ws_id), workspace_id=ws_id)
        pinned_v1 = pin_resource(
            uow,
            scope_id=ScopeId(proj_id),
            kind=ResourceKind.SKILL,
            key="review-methodology",
            version=SemVer.parse("1.0.0"),
            digest=digest_v1,
            manifest={"key": "review-methodology", "nested": {"tags": ["v1"]}},
            pinned_by=actor_id,
            pinned_at=now,
        )
        assert isinstance(pinned_v1.manifest, MappingProxyType)
        uow.commit()

    # Opening a new writable UoW (and a savepoint inside it) must clone MappingProxyType without TypeError
    def _pin_and_abort(uow: UnitOfWork) -> None:
        with uow.savepoint():
            pin_resource(
                uow,
                scope_id=ScopeId(proj_id),
                kind=ResourceKind.SKILL,
                key="review-methodology",
                version=SemVer.parse("9.9.9"),
                digest=digest_tmp,
                manifest={"key": "review-methodology", "version": "9.9.9"},
                pinned_by=actor_id,
                pinned_at=now,
            )
            raise RuntimeError("rollback savepoint")

    with app.uow_factory(RequestMeta("pin-v2", Surface.TEST, None, now), readonly=False) as uow:
        with pytest.raises(RuntimeError, match="rollback savepoint"):
            _pin_and_abort(uow)

        # Rolled-back savepoint entry is gone, while v1 remains intact
        after_sp = list_pinned_resources(uow, scope_id=ScopeId(proj_id))
        assert [str(item.version) for item in after_sp] == ["1.0.0"]

        pin_resource(
            uow,
            scope_id=ScopeId(proj_id),
            kind=ResourceKind.SKILL,
            key="review-methodology",
            version=SemVer.parse("2.0.0"),
            digest=digest_v2,
            manifest={"key": "review-methodology", "nested": {"tags": ["v2"]}},
            pinned_by=actor_id,
            pinned_at=now,
        )
        uow.commit()

    with app.uow_factory(RequestMeta("verify-pins", Surface.TEST, None, now), readonly=True) as uow:
        final_pins = list_pinned_resources(uow, scope_id=ScopeId(proj_id))
        assert sorted(str(item.version) for item in final_pins) == ["1.0.0", "2.0.0"]
        assert all(isinstance(item.manifest, MappingProxyType) for item in final_pins)


def test_memory_uow_clone_snapshot_isolates_memo_on_deepcopy_fallback() -> None:
    """M2 regression: failed deepcopy must not pollute shared memo with partially cloned containers."""
    from copy import deepcopy
    from dataclasses import dataclass
    from types import MappingProxyType
    from typing import Any, NamedTuple

    from planner.adapters.memory.uow import _clone_snapshot

    class _CustomBox:
        def __init__(self, items: dict[str, Any], shared: list[int], tail: list[str]) -> None:
            self.items = items
            self.shared = shared
            self.tail = tail
            self.self_ref: _CustomBox | None = None

    class _BoxTuple(NamedTuple):
        items: dict[str, Any]
        tail: list[str]

    @dataclass
    class _CustomDeepcopyRecord:
        items: dict[str, Any]
        tail: list[str]

        def __deepcopy__(self, memo: dict[int, Any]) -> _CustomDeepcopyRecord:
            return _CustomDeepcopyRecord(
                items=deepcopy(self.items, memo),
                tail=deepcopy(self.tail, memo),
            )

    shared_list = [10, 20]
    box = _CustomBox(
        items={
            "shared": shared_list,
            "first": [1, 2, 3],
            "proxy": MappingProxyType({"nested": [7, 8], "flag": True}),
            "last": [4, 5, 6],
        },
        shared=shared_list,
        tail=["after-proxy"],
    )
    box.self_ref = box

    nt = _BoxTuple(
        items={
            "before": [1, 2],
            "proxy": MappingProxyType({"k": "v"}),
            "after": [3, 4],
        },
        tail=["nt-tail"],
    )

    dc = _CustomDeepcopyRecord(
        items={
            "before": {"a": 1},
            "proxy": MappingProxyType({"x": [9]}),
            "after": {"b": 2},
        },
        tail=["dc-tail"],
    )

    snapshot = _clone_snapshot({"box": box, "nt": nt, "dc": dc})
    cloned_box = snapshot["box"]
    cloned_nt = snapshot["nt"]
    cloned_dc = snapshot["dc"]

    # Every key before AND after MappingProxyType is preserved (no partial-container data loss)
    assert list(cloned_box.items.keys()) == ["shared", "first", "proxy", "last"]
    assert cloned_box.items["first"] == [1, 2, 3]
    assert isinstance(cloned_box.items["proxy"], MappingProxyType)
    assert dict(cloned_box.items["proxy"]) == {"nested": [7, 8], "flag": True}
    assert cloned_box.items["last"] == [4, 5, 6]
    assert cloned_box.tail == ["after-proxy"]
    # Shared identity and cycles remain intact, while mutations are isolated from the original
    assert cloned_box.items["shared"] is cloned_box.shared
    assert cloned_box.shared is not shared_list
    assert cloned_box.self_ref is cloned_box
    box.items["first"].append(999)
    box.items["last"].append(888)
    shared_list.append(30)
    assert cloned_box.items["first"] == [1, 2, 3]
    assert cloned_box.items["last"] == [4, 5, 6]
    assert cloned_box.shared == [10, 20]

    # NamedTuple fallback preserves all dict entries before and after MappingProxyType
    assert list(cloned_nt.items.keys()) == ["before", "proxy", "after"]
    assert cloned_nt.items["before"] == [1, 2]
    assert isinstance(cloned_nt.items["proxy"], MappingProxyType)
    assert dict(cloned_nt.items["proxy"]) == {"k": "v"}
    assert cloned_nt.items["after"] == [3, 4]
    assert cloned_nt.tail == ["nt-tail"]
    nt.items["after"].append(5)
    assert cloned_nt.items["after"] == [3, 4]

    # Dataclass with failing custom __deepcopy__ falls back with clean memo and zero data loss
    assert list(cloned_dc.items.keys()) == ["before", "proxy", "after"]
    assert cloned_dc.items["before"] == {"a": 1}
    assert isinstance(cloned_dc.items["proxy"], MappingProxyType)
    assert dict(cloned_dc.items["proxy"]) == {"x": [9]}
    assert cloned_dc.items["after"] == {"b": 2}
    assert cloned_dc.tail == ["dc-tail"]
    dc.items["after"]["b"] = 99
    assert cloned_dc.items["after"] == {"b": 2}
