"""Unit tests for optional planner modules (knowledge, learning, exports) and planner.plugins."""

from __future__ import annotations

import pathlib
import tomllib
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import pytest

from planner.application_bus.registry import BusRegistry
from planner.background.learning_recompute import LearningRecompute
from planner.background.memory_expirer import MemoryExpirer
from planner.background.vault_push import VaultPush
from planner.kernel.clock import Clock
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import PreconditionFailed
from planner.kernel.id_generator import IdGenerator
from planner.kernel.module_manifest import ModuleManifest
from planner.modules.access.module import MODULE as ACCESS_MODULE
from planner.modules.execution.module import MODULE as EXECUTION_MODULE
from planner.modules.exports.module import MODULE as EXPORTS_MODULE
from planner.modules.knowledge.module import MODULE as KNOWLEDGE_MODULE
from planner.modules.learning.module import MODULE as LEARNING_MODULE
from planner.modules.planning.module import MODULE as PLANNING_MODULE
from planner.platform.schema.registry import DRAFT_2020_12, SchemaRegistry
from planner.plugin_api import (
    API_VERSION,
    CONTROL_PLANE_COMPONENT_KINDS,
    ComponentKind,
    ComponentSpec,
    PluginContext,
    PluginManifest,
    Side,
    requires_planner_matches,
    validate_manifest,
)

_EXPECTED_KINDS = frozenset(
    {
        "stage_handler",
        "blob_backend",
        "event_sink",
        "exporter",
        "knowledge_source",
        "research_source",
    }
)

_EXCLUDED_KINDS = (
    "runtime",
    "isolation",
    "check_runner",
    "integration_target",
    "secret_resolver",
    "token_estimator",
)


def _dummy_schema(urn: str) -> dict[str, Any]:
    return {
        "$schema": DRAFT_2020_12,
        "$id": urn,
        "type": "object",
        "additionalProperties": True,
    }


def _collect_urns(manifests: Iterable[ModuleManifest]) -> dict[str, dict[str, Any]]:
    docs: dict[str, dict[str, Any]] = {}
    for manifest in manifests:
        for op in (*manifest.commands, *manifest.queries):
            for model in (op.dto, op.result):
                urn = getattr(model, "SCHEMA_URN", None)
                if isinstance(urn, str) and urn not in docs:
                    docs[urn] = _dummy_schema(urn)
        for event in manifest.events:
            urn = getattr(event, "event_type", None) or getattr(event, "SCHEMA_URN", None)
            if isinstance(urn, str) and urn not in docs:
                docs[urn] = _dummy_schema(urn)
    return docs


def _all_permissions(manifests: Iterable[ModuleManifest]) -> frozenset[str]:
    perms: set[str] = set()
    for manifest in manifests:
        perms.update(manifest.permissions)
        for op in (*manifest.commands, *manifest.queries):
            if op.permission is not None:
                perms.add(op.permission)
            perms.update(op.permission_alternatives)
    return frozenset(perms)


def _build_registry(*, disabled: frozenset[str] = frozenset()) -> BusRegistry:
    manifests = (
        ACCESS_MODULE,
        PLANNING_MODULE,
        EXECUTION_MODULE,
        KNOWLEDGE_MODULE,
        LEARNING_MODULE,
        EXPORTS_MODULE,
    )
    schemas = SchemaRegistry.from_documents(_collect_urns(manifests))
    return BusRegistry.build(
        manifests,
        schemas=schemas,
        permission_catalog=_all_permissions(manifests),
        disabled_modules=disabled,
    )


def test_optional_module_manifests_metadata() -> None:
    assert KNOWLEDGE_MODULE.optional is True
    assert KNOWLEDGE_MODULE.db_schema == "planner_knowledge"
    assert LEARNING_MODULE.optional is True
    assert LEARNING_MODULE.db_schema == "planner_learning"
    assert EXPORTS_MODULE.optional is True
    assert EXPORTS_MODULE.db_schema == "planner_exports"


def test_all_optional_modules_enabled_register_handlers_and_subscribers() -> None:
    registry = _build_registry()
    assert registry.disabled_modules() == frozenset()

    assert registry.command_by_name("knowledge.remember").name == "knowledge.remember"
    assert registry.query_by_name("knowledge.list_lessons").name == "knowledge.list_lessons"

    assert registry.command_by_name("learning.record_activity").name == "learning.record_activity"
    assert registry.query_by_name("learning.list_candidates").name == "learning.list_candidates"

    assert registry.command_by_name("exports.record_note_written").name == "exports.record_note_written"
    assert registry.query_by_name("exports.list_pending_notes").name == "exports.list_pending_notes"

    subscriber_ids = {s.consumer_id for s in registry.subscribers()}
    assert any(cid.startswith("learning.") for cid in subscriber_ids)
    assert any(cid.startswith("exports.") for cid in subscriber_ids)


@pytest.mark.parametrize(
    ("module_id", "manifest", "sample_cmd", "sample_query"),
    [
        ("knowledge", KNOWLEDGE_MODULE, "knowledge.remember", "knowledge.list_lessons"),
        ("learning", LEARNING_MODULE, "learning.record_activity", "learning.list_candidates"),
        ("exports", EXPORTS_MODULE, "exports.record_note_written", "exports.list_pending_notes"),
    ],
)
def test_disabling_optional_module_unregisters_and_returns_module_disabled(
    module_id: str,
    manifest: ModuleManifest,
    sample_cmd: str,
    sample_query: str,
) -> None:
    registry = _build_registry(disabled=frozenset({module_id}))

    # Core module remains registered and functional.
    assert registry.command_by_name("access.create_principal").name == "access.create_principal"

    # Subscribers of the disabled module are unregistered.
    assert not any(s.consumer_id.startswith(f"{module_id}.") for s in registry.subscribers())

    # Command and query lookups by name and DTO type raise MODULE_DISABLED.
    with pytest.raises(PreconditionFailed) as cmd_err:
        registry.command_by_name(sample_cmd)
    assert cmd_err.value.code is ErrorCode.MODULE_DISABLED

    with pytest.raises(PreconditionFailed) as qry_err:
        registry.query_by_name(sample_query)
    assert qry_err.value.code is ErrorCode.MODULE_DISABLED

    first_cmd_dto = manifest.commands[0].dto
    with pytest.raises(PreconditionFailed) as dto_cmd_err:
        registry.command(first_cmd_dto)
    assert dto_cmd_err.value.code is ErrorCode.MODULE_DISABLED

    first_qry_dto = manifest.queries[0].dto
    with pytest.raises(PreconditionFailed) as dto_qry_err:
        registry.query(first_qry_dto)
    assert dto_qry_err.value.code is ErrorCode.MODULE_DISABLED


def test_disabling_all_optional_modules_preserves_core() -> None:
    registry = _build_registry(disabled=frozenset({"knowledge", "learning", "exports"}))
    assert registry.disabled_modules() == frozenset({"knowledge", "learning", "exports"})
    assert registry.command_by_name("access.create_principal").name == "access.create_principal"
    for name in ("knowledge.remember", "learning.record_activity", "exports.record_note_written"):
        with pytest.raises(PreconditionFailed) as err:
            registry.command_by_name(name)
        assert err.value.code is ErrorCode.MODULE_DISABLED


def test_planner_plugins_only_accepts_six_control_plane_component_kinds() -> None:
    actual = frozenset(k.value for k in ComponentKind)
    assert actual == _EXPECTED_KINDS
    assert len(ComponentKind) == 6
    assert frozenset(ComponentKind) == CONTROL_PLANE_COMPONENT_KINDS

    def _factory(_ctx: PluginContext) -> object:
        return object()

    specs = tuple(
        ComponentSpec(kind=kind, key=f"acme.{kind.value}", side=Side.CONTROL_PLANE, factory=_factory)
        for kind in ComponentKind
    )
    manifest = PluginManifest(
        id="acme.control-plane",
        version="1.0.0",
        plugin_api=API_VERSION,
        requires_planner=">=0.1.0,<1.0",
        title="Acme Control Plane",
        publisher="Acme",
        components=specs,
    )
    validate_manifest(manifest, planner_version="0.1.0")

    for excluded in _EXCLUDED_KINDS:
        with pytest.raises(ValueError, match="is not a valid ComponentKind"):
            ComponentSpec(
                kind=excluded,  # type: ignore[arg-type]
                key=f"acme.{excluded}",
                side=Side.HOST,
                factory=_factory,
            )


def test_planner_plugins_manifest_validation_and_entry_point_group() -> None:
    def _factory(_ctx: PluginContext) -> object:
        return object()

    spec = ComponentSpec(
        kind=ComponentKind.EXPORTER,
        key="acme.markdown",
        side=Side.CONTROL_PLANE,
        factory=_factory,
    )
    bad_id = PluginManifest(
        id="invalid_id",
        version="1.0.0",
        plugin_api=API_VERSION,
        requires_planner=">=0.1.0",
        title="Bad",
        publisher="Acme",
        components=(spec,),
    )
    with pytest.raises(ValueError, match="invalid plugin id"):
        validate_manifest(bad_id)

    bad_api = PluginManifest(
        id="acme.exporter",
        version="1.0.0",
        plugin_api=999,
        requires_planner=">=0.1.0",
        title="Bad API",
        publisher="Acme",
        components=(spec,),
    )
    with pytest.raises(ValueError, match="unsupported plugin_api"):
        validate_manifest(bad_api)

    assert requires_planner_matches("0.1.0", ">=0.1.0,<0.2.0") is True
    assert requires_planner_matches("0.2.0", ">=0.1.0,<0.2.0") is False

    pyproject = pathlib.Path(__file__).resolve().parents[2] / "pyproject.toml"
    parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert "planner.plugins" in parsed["project"]["entry-points"]


def test_background_services_and_baseline_schemas_present() -> None:
    class _Clock(Clock):
        def now(self) -> datetime:
            return datetime.now(UTC)

    class _Ids(IdGenerator):
        def new_id(self) -> Any:
            raise AssertionError("not called")

    class _Bus:
        def dispatch(self, cmd: object, *, actor: object, meta: object) -> object:
            raise AssertionError("not called")

    disabled_knowledge = _build_registry(disabled=frozenset({"knowledge"}))
    with pytest.raises(PreconditionFailed) as err:
        MemoryExpirer(_Bus(), registry=disabled_knowledge, clock=_Clock(), ids=_Ids())
    assert err.value.code is ErrorCode.MODULE_DISABLED

    assert LearningRecompute.__name__ == "LearningRecompute"
    assert VaultPush.__name__ == "VaultPush"

    baseline = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql"
    ).read_text(encoding="utf-8")
    for schema in ("planner_knowledge", "planner_learning", "planner_exports"):
        assert f"CREATE SCHEMA {schema};" in baseline
