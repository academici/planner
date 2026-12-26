"""Build a unified SchemaRegistry from packaged JSON schemas and generated contract metadata."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from enum import Enum
from importlib import import_module
from typing import Any, cast

from planner.application_bus.registry import AnyCommandSpec, AnyQuerySpec
from planner.kernel.json_types import JsonObject, JsonValue
from planner.kernel.module_manifest import ModuleManifest
from planner.modules.execution.public import load_execution_schemas
from planner.modules.planning.public import load_planning_schemas
from planner.platform.config.generated.settings import ModulesSettings
from planner.platform.config.keys import (
    MISSING,
    SECRET_REF_URN,
    KeySpec,
    SectionInfo,
)
from planner.platform.config.registry import SettingsRegistry, schema_closure_digest
from planner.platform.generated.api import Health, Page, Problem, StagedBlobRef
from planner.platform.schema.registry import DRAFT_2020_12, SchemaRegistry
from planner.platform.schema.validator import SchemaValidator, without_dialect

__all__ = [
    "build_schema_registry",
    "build_settings_registry",
    "collect_settings_views",
    "schema_for_dataclass",
]

_KEY_SPEC_URN = "urn:planner:config:key-spec:v1"
_KEY_SPEC_SCHEMA: JsonObject = {
    "$schema": DRAFT_2020_12,
    "$id": _KEY_SPEC_URN,
    "title": "PlannerConfigKeySpec",
    "type": "object",
    "additionalProperties": True,
    "$defs": {
        "section": {
            "type": "object",
            "additionalProperties": True,
        }
    },
}
_SECRET_REF_SCHEMA: JsonObject = {
    "$schema": DRAFT_2020_12,
    "$id": SECRET_REF_URN,
    "title": "PlannerConfigSecretRef",
    "type": "string",
}


_SCALAR_SCHEMAS: Mapping[str, JsonObject] = {
    "str": {"type": "string"},
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
    "null": {"type": "null"},
    "uuid": {"type": "string", "format": "uuid"},
    "datetime": {"type": "string", "format": "date-time"},
    "date": {"type": "string", "format": "date"},
    "any": {},
    "object": {"type": "object"},
    "secret": {"type": "string", "x-planner-secret": True},
}


def _ref_schema(target: Sequence[Any], seen: frozenset[tuple[str, str]]) -> JsonObject:
    if len(target) != 2:
        return {"type": "object"}
    key = (str(target[0]), str(target[1]))
    if key in seen:
        return {"type": "object"}
    mod = import_module(key[0])
    cls: object = getattr(mod, key[1], None)
    if isinstance(cls, type) and issubclass(cls, Enum):
        values = [item.value for item in cls]
        schema: JsonObject = {"enum": values}
        if all(isinstance(v, str) for v in values):
            schema["type"] = "string"
        return schema
    descriptor: object = getattr(mod, f"_SPEC_{key[1]}", None)
    if isinstance(descriptor, tuple):
        desc_tuple = cast("tuple[Any, ...]", descriptor)
        if desc_tuple and str(desc_tuple[0]) != "record":
            return _spec_to_schema(desc_tuple, seen | {key})
    if cls is not None and hasattr(cast("Any", cls), "_FIELDS"):
        return _fields_object_schema(cast("type[Any]", cls), seen | {key})
    return {"type": "object"}


def _enum_schema(target: Sequence[Any]) -> JsonObject:
    if len(target) == 2:
        mod = import_module(str(target[0]))
        enum_cls = getattr(mod, str(target[1]), None)
        if enum_cls is not None:
            values = [item.value for item in enum_cls]
            schema: JsonObject = {"enum": values}
            if all(isinstance(v, str) for v in values):
                schema["type"] = "string"
            return schema
    return {"type": "string"}


def _literal_schema(literals: Sequence[Any]) -> JsonObject:
    vals = list(literals)
    schema: JsonObject = {"enum": vals}
    if vals:
        if all(isinstance(v, str) for v in vals):
            schema["type"] = "string"
        elif all(type(v) is int for v in vals):
            schema["type"] = "integer"
        elif all(isinstance(v, bool) for v in vals):
            schema["type"] = "boolean"
    return schema


def _spec_to_schema(  # noqa: PLR0911 -- explicit codec tag dispatch
    spec: tuple[Any, ...], seen: frozenset[tuple[str, str]] = frozenset()
) -> JsonObject:
    kind = str(spec[0])
    if kind in _SCALAR_SCHEMAS:
        return dict(_SCALAR_SCHEMAS[kind])
    args = spec[1] if len(spec) > 1 else ()
    literals = spec[2] if len(spec) > 2 else ()
    target = spec[3] if len(spec) > 3 else ()
    if kind == "literal":
        return _literal_schema(literals)
    if kind == "enum":
        return _enum_schema(target)
    if kind == "array":
        return {"type": "array", "items": _spec_to_schema(args[0], seen) if args else {}}
    if kind == "tuple":
        items: list[JsonValue] = [_spec_to_schema(branch, seen) for branch in args]
        return {"type": "array", "prefixItems": items, "minItems": len(items), "maxItems": len(items)}
    if kind == "map":
        return {"type": "object", "additionalProperties": _spec_to_schema(args[0], seen) if args else {}}
    if kind == "union":
        return {"anyOf": [_spec_to_schema(branch, seen) for branch in args]}
    if kind in {"ref", "record"}:
        return _ref_schema(target, seen)
    if kind == "never":
        return {"not": {}}
    return {}


def _fields_object_schema(
    cls: type[Any],
    seen: frozenset[tuple[str, str]],
    *,
    additional_properties: bool = False,
) -> JsonObject:
    raw_fields = getattr(cls, "_FIELDS", ())
    properties: dict[str, JsonValue] = {}
    required: list[JsonValue] = []
    for entry in cast("Sequence[tuple[Any, ...]]", raw_fields):
        # _codec.py tuple layout: (wire, name, spec, required, default, has_default, settings_key)
        wire_name = str(entry[0])
        spec = cast("tuple[Any, ...]", entry[2])
        is_req = bool(entry[3])
        is_secret = str(spec[0]) == "secret"
        prop = _spec_to_schema(spec, seen)
        if is_secret:
            prop = {**prop, "x-planner-secret": True}
        properties[wire_name] = prop
        if is_req:
            required.append(wire_name)
    schema: JsonObject = {
        "type": "object",
        "properties": properties,
        "additionalProperties": additional_properties,
    }
    if required:
        schema["required"] = required
    return schema


def schema_for_dataclass(cls: type[Any], urn: str) -> JsonObject:
    """Synthesize a Draft 2020-12 JSON schema from a generated contract class or TypedDict."""
    body = _fields_object_schema(cls, frozenset({(cls.__module__, cls.__name__)}))
    return {
        "$schema": DRAFT_2020_12,
        "$id": urn,
        "title": cls.__name__,
        **body,
    }


def _discover_generated_event_models(
    manifests: Iterable[ModuleManifest],
) -> tuple[dict[str, Any], dict[tuple[str, str], Any]]:
    """Index generated event payload models by URN and by ``(module_id, ClassName)``."""
    by_urn: dict[str, Any] = {}
    by_name: dict[tuple[str, str], Any] = {}
    for manifest in manifests:
        try:
            events_mod = import_module(f"planner.modules.{manifest.id}.generated.events")
        except ImportError:
            continue
        for attr_name in dir(events_mod):
            if attr_name.startswith("_"):
                continue
            obj = getattr(events_mod, attr_name)
            if not hasattr(obj, "_FIELDS"):
                continue
            by_name[(manifest.id, attr_name)] = obj
            urn = getattr(obj, "SCHEMA_URN", None)
            if isinstance(urn, str):
                by_urn[urn] = obj
    return by_urn, by_name


def _schema_from_domain_event_fields(event_cls: type[Any], urn: str) -> JsonObject:
    """Fallback schema synthesis from dataclass fields when no generated wire model exists."""
    properties: dict[str, JsonValue] = {}
    required: list[JsonValue] = []
    if dataclasses.is_dataclass(event_cls):
        for f in dataclasses.fields(event_cls):
            if f.name in {"event_type", "stream_kind"}:
                continue
            properties[f.name] = {}
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                required.append(f.name)
    schema: JsonObject = {
        "$schema": DRAFT_2020_12,
        "$id": urn,
        "title": event_cls.__name__,
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _collect_event_schema(
    event_cls: type[Any],
    urn: str,
    *,
    module_id: str,
    gen_by_urn: Mapping[str, Any],
    gen_by_name: Mapping[tuple[str, str], Any],
) -> JsonObject:
    model = gen_by_name.get((module_id, event_cls.__name__)) or gen_by_urn.get(urn)
    if model is not None and hasattr(model, "_FIELDS"):
        return schema_for_dataclass(cast("type[Any]", model), urn)
    if hasattr(event_cls, "_FIELDS"):
        return schema_for_dataclass(event_cls, urn)
    return _schema_from_domain_event_fields(event_cls, urn)


def _default_to_json(value: Any) -> JsonValue:
    if isinstance(value, Enum):
        return cast("JsonValue", value.value)
    if isinstance(value, tuple | list | set | frozenset):
        return [_default_to_json(item) for item in cast("Iterable[Any]", value)]
    if isinstance(value, Mapping):
        return {str(k): _default_to_json(v) for k, v in cast("Mapping[Any, Any]", value).items()}
    return cast("JsonValue", value)


def _settings_leaf_schema(
    spec: tuple[Any, ...],
    *,
    has_default: bool,
    default_value: Any,
    group: str,
    order: int,
    override_default: JsonValue | None = None,
) -> JsonObject:
    kind = str(spec[0])
    is_secret = kind == "secret"
    if is_secret:
        leaf: JsonObject = {"$ref": SECRET_REF_URN}
    else:
        leaf = _spec_to_schema(spec)
        if kind in {"literal", "enum"} and "type" not in leaf:
            enum_vals = leaf.get("enum")
            if isinstance(enum_vals, list) and all(isinstance(v, str) for v in enum_vals):
                leaf["type"] = "string"
        if kind == "any" and not leaf:
            leaf["type"] = "object"
    nullable = True
    if override_default is not None:
        leaf["default"] = override_default
        nullable = False
    elif default_value is not None:
        leaf["default"] = _default_to_json(default_value)
        nullable = False
    elif has_default:
        leaf["default"] = None
        nullable = True
    elif kind == "array":
        leaf["default"] = []
        nullable = False
    elif kind == "map":
        leaf["default"] = {}
        nullable = False
    leaf["x-planner"] = {
        "chain": "work",
        "levels": ["instance", "workspace", "project"],
        "merge": "replace",
        "reload": "live",
        "override": True,
        "sensitivity": "secret" if is_secret else "public",
        "portable": True,
        "lockable": True,
        "nullable": nullable,
        "pack": True,
        "confirm": False,
        "ui": {"group": group, "order": order, "widget": "text"},
    }
    return leaf


def _settings_group_properties(
    cls: type[Any],
    *,
    group_name: str,
    counter: list[int],
    default_overrides: Mapping[str, JsonValue],
) -> JsonObject:
    properties: dict[str, JsonValue] = {}
    raw_fields = getattr(cls, "_FIELDS", ())
    for entry in cast("Sequence[tuple[Any, ...]]", raw_fields):
        wire_name = str(entry[0])
        spec = cast("tuple[Any, ...]", entry[2])
        default_val = entry[4] if len(entry) > 4 else None
        has_default = bool(entry[5]) if len(entry) > 5 else False
        setting_key = entry[6] if len(entry) > 6 else None
        if not setting_key and str(spec[0]) in {"record", "ref"}:
            target = spec[3] if len(spec) > 3 else ()
            if len(target) == 2:
                nested_cls = getattr(import_module(str(target[0])), str(target[1]), None)
                if nested_cls is not None and hasattr(nested_cls, "_FIELDS"):
                    properties[wire_name] = {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": _settings_group_properties(
                            nested_cls,
                            group_name=wire_name,
                            counter=counter,
                            default_overrides=default_overrides,
                        ),
                    }
                    continue
        counter[0] += 1
        override_val = default_overrides.get(str(setting_key)) if isinstance(setting_key, str) else None
        properties[wire_name] = _settings_leaf_schema(
            spec,
            has_default=has_default,
            default_value=default_val,
            group=group_name,
            order=counter[0],
            override_default=override_val,
        )
    return properties


def _settings_section_schema(
    section_id: str,
    view_cls: type[Any],
    *,
    owner: str,
    default_overrides: Mapping[str, JsonValue],
) -> JsonObject:
    urn = str(getattr(view_cls, "SCHEMA_URN", f"urn:planner:settings:{section_id}:v1"))
    counter = [0]
    props = _settings_group_properties(
        view_cls,
        group_name=section_id,
        counter=counter,
        default_overrides=default_overrides,
    )
    return {
        "$schema": DRAFT_2020_12,
        "$id": urn,
        "title": view_cls.__name__,
        "type": "object",
        "additionalProperties": False,
        "x-planner-section": {
            "id": section_id,
            "owner": owner,
            "title": section_id.replace("_", " ").title(),
        },
        "x-planner-codegen": {
            "python": {"kind": "settings_view"},
        },
        "properties": props,
    }


def collect_settings_views(manifests: Iterable[ModuleManifest]) -> dict[str, tuple[str, type[Any]]]:
    """Return ``{section_id: (owner, ViewClass)}`` for platform and all declared module settings sections."""
    found: dict[str, tuple[str, type[Any]]] = {"modules": ("platform", ModulesSettings)}
    for manifest in manifests:
        try:
            settings_mod = import_module(f"planner.modules.{manifest.id}.settings")
        except ImportError:
            continue
        views = getattr(settings_mod, "VIEWS", None)
        if isinstance(views, Mapping):
            for section_id, view_cls in cast("Mapping[str, type[Any]]", views).items():
                if hasattr(view_cls, "SCHEMA_URN") and hasattr(view_cls, "_FIELDS"):
                    found[section_id] = (manifest.id, view_cls)
    return found


def build_schema_registry(
    manifests: Iterable[ModuleManifest],
    *,
    disabled_modules: Iterable[str] = (),
) -> SchemaRegistry:
    """Load packaged JSON schemas and register schemas for every declared module contract."""
    manifest_tuple = tuple(manifests)
    disabled_set = frozenset(disabled_modules)
    optional_names = tuple(m.id for m in manifest_tuple if m.optional)
    default_overrides: dict[str, JsonValue] = {
        f"modules.{name}.enabled": name not in disabled_set for name in optional_names
    }
    docs: dict[str, Mapping[str, JsonValue]] = {
        _KEY_SPEC_URN: _KEY_SPEC_SCHEMA,
        SECRET_REF_URN: _SECRET_REF_SCHEMA,
    }
    for api_model in (Health, Page, Problem, StagedBlobRef):
        docs[api_model.SCHEMA_URN] = schema_for_dataclass(api_model, api_model.SCHEMA_URN)
    base = load_execution_schemas(SchemaRegistry.load_default())
    for registry in (base, load_planning_schemas()):
        for urn in registry.urns():
            docs[urn] = dict(registry.get(urn))

    for section_id, (owner, view_cls) in collect_settings_views(manifest_tuple).items():
        urn = str(view_cls.SCHEMA_URN)
        if urn not in docs:
            docs[urn] = _settings_section_schema(
                section_id,
                view_cls,
                owner=owner,
                default_overrides=default_overrides,
            )

    gen_events_by_urn, gen_events_by_name = _discover_generated_event_models(manifest_tuple)

    for manifest in manifest_tuple:
        for op in cast("tuple[AnyCommandSpec | AnyQuerySpec, ...]", (*manifest.commands, *manifest.queries)):
            for model in (op.dto, op.result):
                urn = getattr(model, "SCHEMA_URN", None)
                if isinstance(urn, str) and urn not in docs:
                    docs[urn] = schema_for_dataclass(model, urn)
        for event_cls in manifest.events:
            urn = getattr(event_cls, "event_type", None)
            if isinstance(urn, str) and urn not in docs:
                docs[urn] = _collect_event_schema(
                    event_cls,
                    urn,
                    module_id=manifest.id,
                    gen_by_urn=gen_events_by_urn,
                    gen_by_name=gen_events_by_name,
                )
    return SchemaRegistry.from_documents(docs)


def _walk_settings_leaves(
    node: Mapping[str, JsonValue],
    prefix: str,
    *,
    section_id: str,
    owner: str,
    free_registry: Mapping[str, Mapping[str, JsonValue]],
    specs: dict[str, KeySpec],
    compiled: dict[str, SchemaValidator],
    section_keys: list[str],
) -> None:
    props = node.get("properties")
    if not isinstance(props, Mapping):
        return
    for name, child in cast("Mapping[str, JsonValue]", props).items():
        if not isinstance(child, Mapping):
            continue
        typed_child = cast("Mapping[str, JsonValue]", child)
        path = f"{prefix}.{name}"
        if "x-planner" in typed_child:
            value_schema = {
                k: v for k, v in typed_child.items() if k not in {"default", "description", "x-planner"}
            }
            default = typed_child.get("default", MISSING)
            spec = KeySpec.from_metadata(
                key=path,
                section=section_id,
                owner=owner,
                value_schema=value_schema,
                default=default,
                description=str(typed_child.get("description", "")),
                x_planner=cast("Mapping[str, JsonValue]", typed_child["x-planner"]),
            )
            validator = SchemaValidator(
                without_dialect(value_schema),
                free_registry,
                dialect_free_inputs=True,
            )
            specs[path] = spec
            compiled[path] = validator
            section_keys.append(path)
        elif typed_child.get("type") == "object" and isinstance(typed_child.get("properties"), Mapping):
            _walk_settings_leaves(
                typed_child,
                path,
                section_id=section_id,
                owner=owner,
                free_registry=free_registry,
                specs=specs,
                compiled=compiled,
                section_keys=section_keys,
            )


def build_settings_registry(
    schemas: SchemaRegistry,
    manifests: Iterable[ModuleManifest],
) -> SettingsRegistry:
    """Build a complete SettingsRegistry from registered settings section schemas and typed views."""
    free_registry = schemas.dialect_free_registry()
    settings_map = collect_settings_views(manifests)
    specs: dict[str, KeySpec] = {}
    sections: dict[str, SectionInfo] = {}
    compiled: dict[str, SchemaValidator] = {}
    urns: list[str] = []

    for section_id, (owner, view_cls) in settings_map.items():
        urn = str(view_cls.SCHEMA_URN)
        if urn not in schemas.urns():
            continue
        urns.append(urn)
        document = schemas.get(urn)
        section_keys: list[str] = []
        _walk_settings_leaves(
            document,
            section_id,
            section_id=section_id,
            owner=owner,
            free_registry=free_registry,
            specs=specs,
            compiled=compiled,
            section_keys=section_keys,
        )
        sections[section_id] = SectionInfo(
            id=section_id,
            owner=owner,
            title=section_id.replace("_", " ").title(),
            schema_urn=urn,
            view=view_cls,
            validators=(),
            keys=tuple(section_keys),
        )
    digest = schema_closure_digest(schemas, urns) if urns else "sha256:" + "0" * 64
    return SettingsRegistry(specs, sections, {}, compiled, digest)
