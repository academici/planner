"""Declarative HTTP route definitions, DTO binding, and ETag/If-Match wiring."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, NoReturn, cast
from uuid import UUID

from planner.application_bus.registry import IdempotencyMode
from planner.kernel.actor import Actor
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import error_for
from planner.kernel.ids import HostId
from planner.kernel.json_types import JsonObject
from planner.kernel.ports_uow import RequestMeta
from planner.platform.schema.registry import SchemaRegistry

from .etag import check_version

__all__ = [
    "HostMetadataFactory",
    "Route",
    "RouteTable",
    "build_route_table",
    "decode_scope",
    "encode_scope",
]

type HostMetadataFactory = Callable[[RequestMeta, HostId], RequestMeta]
_NIL_UUID = "00000000-0000-0000-0000-000000000000"


def _invalid(message: str) -> NoReturn:
    raise error_for(ErrorCode.SCHEMA_INVALID, message)


def decode_scope(value: str) -> dict[str, Any]:
    if value == "instance":
        return {"kind": "instance", "id": _NIL_UUID}
    kind, sep, identifier = value.partition(":")
    if not sep or kind not in {"instance", "workspace", "project", "plan", "run", "host"}:
        _invalid("Invalid scope")
    try:
        return {"kind": kind, "id": str(UUID(identifier))}
    except ValueError:
        _invalid("Invalid scope UUID")


def _settings_scope(scope: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"level": scope["kind"]}
    if scope["kind"] != "instance" and scope["id"] is not None:
        result["scope_id"] = scope["id"]
    return result


def encode_scope(value: Mapping[str, Any]) -> str:
    settings = "level" in value
    kind_key, id_key = ("level", "scope_id") if settings else ("kind", "id")
    kind, identifier = value.get(kind_key), value.get(id_key)
    wire = "instance" if kind == "instance" and identifier in (None, _NIL_UUID) else f"{kind}:{identifier}"
    scope = decode_scope(wire)
    expected = (
        {"kind": "instance", "id": identifier}
        if not settings and kind == "instance" and identifier in (None, _NIL_UUID)
        else scope
    )
    actual = {k: v for k, v in value.items() if k != "label"} if settings else dict(value)
    if (_settings_scope(scope) if settings else expected) != actual:
        _invalid("Invalid scope")
    return wire


def _resolve(schema: Any, resolver: Any, seen: frozenset[int] = frozenset()) -> Iterator[tuple[Any, Any]]:
    if not isinstance(schema, Mapping):
        return
    shape = cast("Mapping[str, Any]", schema)
    if id(shape) in seen:
        raise ValueError("Circular field reference")
    seen = seen | {id(shape)}
    yield shape, resolver
    if "$ref" in shape:
        resolved = resolver.lookup(shape["$ref"])
        yield from _resolve(resolved.contents, resolved.resolver, seen)
    for member in shape.get("allOf", ()):
        yield from _resolve(member, resolver, seen)


def _dto_schema(schemas: SchemaRegistry, dto: type[Any]) -> Iterator[tuple[Any, Any]]:
    schema = schemas.get(dto.SCHEMA_URN)
    return _resolve(schema, schemas.resolver_for(schema))


def _property(schemas: SchemaRegistry, dto: type[Any], path: str) -> tuple[Any, ...]:
    nodes = tuple(_dto_schema(schemas, dto))
    for part in path.split("."):
        properties = [
            (props[part], resolver)
            for schema, resolver in nodes
            if part in (props := schema.get("properties", {}))
        ]
        if not properties:
            raise ValueError(f"Unknown DTO field {dto.__name__}.{path}")
        nodes = tuple(node for schema, resolver in properties for node in _resolve(schema, resolver))
    return tuple(schema for schema, _ in nodes)


def _parameter(value: str, schemas: tuple[Any, ...]) -> Any:
    props = {name for schema in schemas for name in schema.get("properties", {})}
    if {"kind", "id"} <= props:
        return decode_scope(value)
    if {"level", "scope_id"} <= props:
        return _settings_scope(decode_scope(value))
    types = [schema.get("type") for schema in schemas]
    if any(kind == "integer" or (isinstance(kind, list) and "integer" in kind) for kind in types):
        if not re.fullmatch(r"-?(0|[1-9][0-9]*)", value):
            _invalid("Invalid integer parameter")
        return int(value)
    if "boolean" in types:
        if value not in {"true", "false"}:
            _invalid("Invalid boolean parameter")
        return value == "true"
    if any(kind == "object" or (isinstance(kind, list) and "object" in kind) for kind in types):
        try:
            parsed: object = json.loads(value)
        except (ValueError, RecursionError):
            _invalid("Invalid JSON object parameter")
        if not isinstance(parsed, dict):
            _invalid("Invalid JSON object parameter")
        return cast("JsonObject", parsed)
    return value


@dataclass(frozen=True, slots=True)
class Route:
    """Declarative bus-backed HTTP route."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    result_type: type[Any]
    command: type[Any] | None = None
    query: type[Any] | None = None
    path_params: Mapping[str, str] = field(default_factory=dict[str, str])
    query_params: Mapping[str, str] = field(default_factory=dict[str, str])
    body: Literal["json", "merge_patch", "none"] = "json"
    success_status: int = 200
    idempotency: IdempotencyMode = IdempotencyMode.FORBIDDEN
    etag_from: str | None = None
    if_match_to: str | None = None
    tags: tuple[str, ...] = ()
    operation_id: str | None = None
    internal: bool = False
    body_limit_key: str = "api.limits.max_body_bytes"
    path_guards: Mapping[str, str] = field(default_factory=dict[str, str])
    host_metadata: HostMetadataFactory | None = None
    require_worker: bool = False

    def __post_init__(self) -> None:
        for name in ("path_params", "query_params", "path_guards"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        object.__setattr__(self, "tags", tuple(self.tags))
        if (self.command is None) == (self.query is None):
            raise ValueError("Route needs exactly one command or query")
        if self.query is not None and self.idempotency != IdempotencyMode.FORBIDDEN:
            raise ValueError("Queries forbid idempotency keys")

    @property
    def dto_type(self) -> type[Any]:
        return cast("type[Any]", self.command or self.query)

    @property
    def bus_name(self) -> str:
        parts = self.dto_type.SCHEMA_URN.split(":")
        return f"{parts[2]}.{parts[-2].replace('-', '_')}"

    @property
    def effective_operation_id(self) -> str:
        return self.operation_id or self.bus_name.replace(".", "_")

    def requires_if_match(self, schemas: SchemaRegistry) -> bool:
        if self.if_match_to is None:
            return False
        return any(
            self.if_match_to in part.get("required", ()) for part, _ in _dto_schema(schemas, self.dto_type)
        )

    def bind(
        self,
        body: Mapping[str, Any],
        path: Mapping[str, str],
        query: Mapping[str, str],
        *,
        actor: Actor | None = None,
        schemas: SchemaRegistry,
        version: int | None = None,
    ) -> Any:
        merged = self._dto_body(body, schemas)
        if version is not None and self.if_match_to is not None:
            supplied = merged.setdefault(self.if_match_to, version)
            if supplied is not None and type(supplied) is not int:
                _invalid("Invalid body version")
            check_version(version, supplied)
        for key, guard in self.path_guards.items():
            grant = None if actor is None else actor.grant
            expected = None if grant is None else grant.scope_id
            if guard != "actor.grant.scope_id" or expected is None or path.get(key) != str(expected):
                raise error_for(ErrorCode.FORBIDDEN, "Path does not match token scope")
        for source, mapping in ((path, self.path_params), (query, self.query_params)):
            for key, target in mapping.items():
                if key not in source:
                    continue
                schema = _property(schemas, self.dto_type, target)
                value = _parameter(source[key], schema)
                node: dict[str, Any] = merged
                parts = target.split(".")
                for part in parts[:-1]:
                    if part not in node:
                        node[part] = {}
                    if not isinstance(node[part], dict):
                        _invalid("Path/body collision")
                    node = cast("dict[str, Any]", node[part])
                leaf = parts[-1]
                if leaf in node:
                    existing: Any = node[leaf]
                    if isinstance(existing, str) and isinstance(value, dict):
                        existing = _parameter(existing, schema)
                    if type(cast("Any", existing)) is not type(cast("Any", value)) or existing != value:
                        _invalid("Path/body collision")
                node[leaf] = value
        schemas.require_valid(self.dto_type.SCHEMA_URN, merged)
        return self.dto_type.from_json(merged)

    def _dto_body(self, body: Mapping[str, Any], schemas: SchemaRegistry) -> dict[str, Any]:
        merged = copy.deepcopy(dict(body))
        if self.body == "merge_patch":
            field_name = "merge_patch"
        elif self.method == "PUT" and "schema" in merged:
            field_name = "document"
        else:
            return merged
        if field_name in merged or not any(
            field_name in part.get("properties", {}) for part, _ in _dto_schema(schemas, self.dto_type)
        ):
            return merged
        if self.if_match_to is not None and self.if_match_to in merged:
            version = merged.pop(self.if_match_to)
            return {field_name: merged, self.if_match_to: version}
        return {field_name: merged}


class RouteTable:
    """Validated collection of unique declarative routes."""

    def __init__(self, routes: Iterable[Route]) -> None:
        items = tuple(routes)
        seen: set[tuple[str, str]] = set()
        seen_ops: set[str] = set()
        for route in items:
            key = (route.method, route.path)
            if key in seen:
                raise ValueError(f"Duplicate HTTP route {route.method} {route.path}")
            seen.add(key)
            op_id = route.effective_operation_id
            if op_id in seen_ops:
                raise ValueError(f"Duplicate HTTP operationId {op_id!r}")
            seen_ops.add(op_id)
        self._routes = items

    def describe(self) -> tuple[Route, ...]:
        return self._routes


def build_route_table(routes: Iterable[Route]) -> RouteTable:
    return RouteTable(routes)
