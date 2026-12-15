"""Runtimes event schema loader merging module-local schemas into a real ``SchemaRegistry``."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
from importlib import resources

from planner.kernel.json_types import JsonValue
from planner.modules.runtimes.domain.events import EVENT_TYPES
from planner.platform.schema.registry import SchemaRegistry

__all__ = ["load_runtimes_schemas"]


@cache
def _module_schemas() -> SchemaRegistry:
    return SchemaRegistry.load(resources.files("planner.modules.runtimes").joinpath("schemas"), validate=True)


def load_runtimes_schemas(base: SchemaRegistry | None = None) -> SchemaRegistry:
    """Return a real ``SchemaRegistry`` containing ``base`` plus all runtimes event schemas."""
    resolved_base = SchemaRegistry.load_default() if base is None else base
    if all(urn in resolved_base.urns() for urn in EVENT_TYPES):
        return resolved_base
    docs: dict[str, Mapping[str, JsonValue]] = {
        urn: dict(resolved_base.get(urn)) for urn in resolved_base.urns()
    }
    local = _module_schemas()
    for urn in local.urns():
        docs[urn] = dict(local.get(urn))
    return SchemaRegistry.from_documents(docs)
