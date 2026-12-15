"""Planning schema registry loader with module-local schema fallback."""

from __future__ import annotations

from functools import cache
from importlib import resources

from planner.modules.planning.domain.specification import SPECIFICATION_URN
from planner.platform.schema.registry import SchemaRegistry

__all__ = ["load_planning_schemas"]


@cache
def load_planning_schemas() -> SchemaRegistry:
    """Return a ``SchemaRegistry`` containing ``SPECIFICATION_URN``."""
    default = SchemaRegistry.load_default()
    if SPECIFICATION_URN in default.urns():
        return default
    return SchemaRegistry.load(resources.files("planner.modules.planning").joinpath("schemas"))
