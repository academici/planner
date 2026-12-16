"""Dynamic loader for ``jsonschema`` / ``referencing`` with offline structural fallback."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from importlib import import_module
from types import ModuleType
from typing import Any, cast

from planner.platform.schema.findings import SchemaIssue, json_pointer
from planner.platform.schema.formats import KNOWN_FORMATS, check_format

__all__ = [
    "OfflineResolver",
    "has_jsonschema",
    "load_jsonschema",
    "load_referencing",
    "offline_check_schema",
    "offline_iter_errors",
]


def load_jsonschema() -> tuple[ModuleType, ModuleType, ModuleType] | None:
    """Return ``(jsonschema, jsonschema.exceptions, jsonschema.validators)`` if installed."""
    try:
        js = import_module("jsonschema")
        exc = import_module("jsonschema.exceptions")
        vals = import_module("jsonschema.validators")
    except ModuleNotFoundError:
        return None
    return js, exc, vals


def load_referencing() -> tuple[ModuleType, ModuleType, ModuleType] | None:
    """Return ``(referencing, referencing.exceptions, referencing.jsonschema)`` if installed."""
    try:
        ref = import_module("referencing")
        exc = import_module("referencing.exceptions")
        js = import_module("referencing.jsonschema")
    except ModuleNotFoundError:
        return None
    return ref, exc, js


def has_jsonschema() -> bool:
    return load_jsonschema() is not None and load_referencing() is not None


class _Resolved:
    def __init__(self, contents: Any, resolver: OfflineResolver) -> None:
        self.contents = contents
        self.resolver = resolver


class OfflineResolver:
    """Minimal offline ``$ref`` resolver supporting ``#/...`` and registered URNs."""

    def __init__(self, documents: Mapping[str, Any], root: Any, base_uri: str = "") -> None:
        self._documents = documents
        self._root = root
        self._base_uri = base_uri

    def in_subresource(self, resource: Any) -> OfflineResolver:
        contents: Any = getattr(resource, "contents", resource)
        base: Any = (
            cast("Mapping[str, Any]", contents).get("$id", self._base_uri)
            if isinstance(contents, Mapping)
            else self._base_uri
        )
        return OfflineResolver(self._documents, contents, str(base))

    def dynamic_scope(self) -> list[tuple[str, Any]]:
        return [(self._base_uri, self._root)] if self._base_uri else []

    def lookup(self, ref: str) -> _Resolved:
        uri, has_frag, pointer = ref.partition("#")
        target_doc: Any
        new_base = self._base_uri
        if not uri:
            target_doc = self._root
        elif uri in self._documents:
            target_doc = self._documents[uri]
            new_base = uri
        else:
            raise LookupError(f"unresolved reference {ref!r}")
        if not has_frag or not pointer:
            return _Resolved(target_doc, OfflineResolver(self._documents, target_doc, new_base))
        if not pointer.startswith("/"):
            raise LookupError(f"unsupported anchor reference {ref!r}")
        cur: Any = target_doc
        for part in pointer[1:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            if isinstance(cur, Mapping):
                cur_map = cast("Mapping[str, Any]", cur)
                if key not in cur_map:
                    raise LookupError(f"unresolved pointer {ref!r}")
                cur = cur_map[key]
            elif isinstance(cur, list):
                cur_list = cast("list[Any]", cur)
                idx = int(key)
                if idx < 0 or idx >= len(cur_list):
                    raise LookupError(f"unresolved pointer {ref!r}")
                cur = cur_list[idx]
            else:
                raise LookupError(f"unresolved pointer {ref!r}")
        return _Resolved(cur, OfflineResolver(self._documents, target_doc, new_base))


def offline_check_schema(schema: object) -> None:
    """Lightweight Draft 2020-12 structural check when ``jsonschema`` is absent."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, Mapping):
        raise ValueError("schema must be an object or boolean")
    typed = cast("Mapping[str, Any]", schema)
    if "type" in typed:
        t = typed["type"]
        allowed = {"null", "boolean", "object", "array", "number", "string", "integer"}
        if isinstance(t, str):
            if t not in allowed:
                raise ValueError(f"unknown schema type {t!r}")
        elif isinstance(t, list):
            if not t or not all(isinstance(x, str) and x in allowed for x in cast("list[object]", t)):
                raise ValueError("invalid schema type list")
        else:
            raise ValueError("type must be string or array")
    for kw in ("properties", "$defs", "definitions"):
        if kw in typed and not isinstance(typed[kw], Mapping):
            raise ValueError(f"{kw} must be an object")


def _matches_type(instance: object, expected: str) -> bool:
    if expected == "null":
        return instance is None
    if expected == "boolean":
        return isinstance(instance, bool)
    if expected == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if expected == "number":
        return (
            isinstance(instance, (int, float)) and not isinstance(instance, bool) and math.isfinite(instance)
        )
    if expected == "string":
        return isinstance(instance, str)
    if expected == "array":
        return isinstance(instance, list)
    if expected == "object":
        return isinstance(instance, dict)
    return True


def _check_scalar_constraints(
    schema: Mapping[str, Any],
    instance: object,
    path: tuple[str | int, ...],
    sp: tuple[str | int, ...],
) -> Iterator[SchemaIssue]:
    if "const" in schema and (instance != schema["const"] or type(instance) is not type(schema["const"])):
        yield SchemaIssue(json_pointer(path), json_pointer((*sp, "const")), "const", "const mismatch")
    if "enum" in schema:
        members = schema["enum"]
        if isinstance(members, list) and not any(
            instance == m and type(instance) is type(m) for m in cast("list[object]", members)
        ):
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "enum")), "enum", "value not in enum")
    if isinstance(instance, str):
        min_len = schema.get("minLength")
        if isinstance(min_len, int) and len(instance) < min_len:
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "minLength")), "minLength", "too short")
        max_len = schema.get("maxLength")
        if isinstance(max_len, int) and len(instance) > max_len:
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "maxLength")), "maxLength", "too long")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, instance) is None:
            yield SchemaIssue(
                json_pointer(path), json_pointer((*sp, "pattern")), "pattern", "does not match pattern"
            )
        fmt = schema.get("format")
        if isinstance(fmt, str) and fmt in KNOWN_FORMATS and not check_format(fmt, instance):
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "format")), "format", f"invalid {fmt}")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "minimum")), "minimum", "below minimum")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and instance > maximum:
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "maximum")), "maximum", "above maximum")


def _check_container_constraints(
    schema: Mapping[str, Any],
    instance: object,
    resolver: OfflineResolver,
    path: tuple[str | int, ...],
    sp: tuple[str | int, ...],
    secret_hook: Callable[[object], None] | None,
) -> Iterator[SchemaIssue]:
    if isinstance(instance, dict):
        obj = cast("dict[str, object]", instance)
        required = schema.get("required")
        if isinstance(required, list):
            for req in cast("list[str]", required):
                if req not in obj:
                    yield SchemaIssue(
                        json_pointer(path), json_pointer((*sp, "required")), "required", f"{req!r} required"
                    )
        props = schema.get("properties")
        prop_map: Mapping[str, Any] = cast("Mapping[str, Any]", props) if isinstance(props, Mapping) else {}
        for k, v in obj.items():
            if k in prop_map:
                yield from offline_iter_errors(
                    prop_map[k], v, resolver, (*path, k), (*sp, "properties", k), secret_hook
                )
        addl = schema.get("additionalProperties", True)
        if addl is False:
            for k in obj:
                if k not in prop_map:
                    yield SchemaIssue(
                        json_pointer(path),
                        json_pointer((*sp, "additionalProperties")),
                        "additionalProperties",
                        k,
                    )
        elif isinstance(addl, Mapping):
            addl_schema = cast("Mapping[str, Any]", addl)
            for k, v in obj.items():
                if k not in prop_map:
                    yield from offline_iter_errors(
                        addl_schema, v, resolver, (*path, k), (*sp, "additionalProperties"), secret_hook
                    )
    if isinstance(instance, list) and "items" in schema:
        item_schema = schema["items"]
        for idx, item in enumerate(cast("list[object]", instance)):
            yield from offline_iter_errors(
                item_schema, item, resolver, (*path, idx), (*sp, "items"), secret_hook
            )


def offline_iter_errors(
    schema: object,
    instance: object,
    resolver: OfflineResolver,
    path: tuple[str | int, ...] = (),
    sp: tuple[str | int, ...] = (),
    secret_hook: Callable[[object], None] | None = None,
) -> Iterator[SchemaIssue]:
    """Structural Draft 2020-12 validator used only when ``jsonschema`` is not installed."""
    if isinstance(schema, bool):
        if not schema:
            yield SchemaIssue(json_pointer(path), json_pointer(sp), "false", "schema is false")
        return
    if not isinstance(schema, Mapping):
        return
    typed = cast("Mapping[str, Any]", schema)
    if typed.get("x-planner-secret") is True and secret_hook is not None:
        secret_hook(instance)
    if "$ref" in typed and isinstance(typed["$ref"], str):
        resolved = resolver.lookup(typed["$ref"])
        yield from offline_iter_errors(
            resolved.contents, instance, resolved.resolver, path, (*sp, "$ref"), secret_hook
        )
    if "type" in typed:
        expected = typed["type"]
        types = (expected,) if isinstance(expected, str) else tuple(cast("Iterable[str]", expected))
        if not any(_matches_type(instance, item) for item in types):
            yield SchemaIssue(
                json_pointer(path),
                json_pointer((*sp, "type")),
                "type",
                f"expected {expected!r}",
            )
            return
    yield from _check_scalar_constraints(typed, instance, path, sp)
    yield from _check_container_constraints(typed, instance, resolver, path, sp, secret_hook)
    for kw in ("allOf",):
        if isinstance(typed.get(kw), list):
            for idx, sub in enumerate(cast("list[Any]", typed[kw])):
                yield from offline_iter_errors(sub, instance, resolver, path, (*sp, kw, idx), secret_hook)
    if isinstance(typed.get("anyOf"), list):
        subs = cast("list[Any]", typed["anyOf"])
        if not any(not list(offline_iter_errors(sub, instance, resolver, path, (), None)) for sub in subs):
            yield SchemaIssue(json_pointer(path), json_pointer((*sp, "anyOf")), "anyOf", "no branch matched")
    if isinstance(typed.get("oneOf"), list):
        subs = cast("list[Any]", typed["oneOf"])
        matched = sum(
            1 for sub in subs if not list(offline_iter_errors(sub, instance, resolver, path, (), None))
        )
        if matched != 1:
            yield SchemaIssue(
                json_pointer(path), json_pointer((*sp, "oneOf")), "oneOf", f"matched {matched} branches"
            )
