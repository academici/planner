"""Execution event schema loader merging module-local schemas into a real ``SchemaRegistry``."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
from importlib import resources

from planner.kernel.json_types import JsonValue
from planner.modules.context.public import load_context_schemas
from planner.modules.execution.domain.events import EVENT_TYPES
from planner.modules.runtimes.public import load_runtimes_schemas
from planner.platform.schema.registry import SchemaRegistry

__all__ = ["load_execution_schemas"]


@cache
def _module_schemas() -> SchemaRegistry:
    root = resources.files("planner.modules.execution").joinpath("schemas")
    return SchemaRegistry.load(root, validate=True)


def load_execution_schemas(
    base: SchemaRegistry | None = None,
    *,
    include_dependencies: bool = True,
) -> SchemaRegistry:
    """Return a real ``SchemaRegistry`` containing ``base`` plus execution (and dependency) event schemas."""
    resolved_base = SchemaRegistry.load_default() if base is None else base
    if include_dependencies:
        resolved_base = load_runtimes_schemas(resolved_base)
        resolved_base = load_context_schemas(resolved_base)
    if all(urn in resolved_base.urns() for urn in EVENT_TYPES):
        return resolved_base
    docs: dict[str, Mapping[str, JsonValue]] = {
        urn: dict(resolved_base.get(urn)) for urn in resolved_base.urns()
    }
    local = _module_schemas()
    for urn in local.urns():
        docs[urn] = dict(local.get(urn))
    return SchemaRegistry.from_documents(docs)
