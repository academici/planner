"""Offline schema compatibility comparison (input, output, and shared defs)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, NamedTuple, cast

__all__ = ["DIRECTIONS", "Change", "compare_schemas", "direction"]

DIRECTIONS = frozenset({"input", "output", "both"})
_URN_RE = re.compile(r"urn:planner:[a-z][a-z0-9_-]*(?::[a-z0-9][a-z0-9._-]*)+:v[1-9][0-9]*")


class Change(NamedTuple):
    path: str
    rule: str
    breaking: bool
    message: str


def direction(urn: str) -> str:
    """Classify compatibility direction from canonical ``urn:planner:`` segments."""
    if _URN_RE.fullmatch(urn) is None:
        raise ValueError(f"Invalid planner schema URN {urn!r}")
    parts = urn.split(":")
    kind = parts[3]
    if kind == "defs":
        return "both"
    if kind in {"result", "view", "event", "host-result", "tool-output"}:
        return "output"
    return "input"


def _compare_one_way(old: Mapping[str, Any], new: Mapping[str, Any], path: str = "") -> list[Change]:
    changes: list[Change] = []
    old_type, new_type = old.get("type"), new.get("type")
    if old_type != new_type:
        changes.append(Change(path, "type-changed", True, f"type changed from {old_type!r} to {new_type!r}"))
    old_req = (
        set(cast("list[str]", old.get("required", []))) if isinstance(old.get("required"), list) else set()
    )
    new_req = (
        set(cast("list[str]", new.get("required", []))) if isinstance(new.get("required"), list) else set()
    )
    changes.extend(
        Change(f"{path}/{added}", "required-added", True, f"required property {added!r} added")
        for added in sorted(new_req - old_req)
    )
    old_props = (
        cast("Mapping[str, Any]", old.get("properties", {}))
        if isinstance(old.get("properties"), Mapping)
        else {}
    )
    new_props = (
        cast("Mapping[str, Any]", new.get("properties", {}))
        if isinstance(new.get("properties"), Mapping)
        else {}
    )
    if new.get("additionalProperties") is False:
        changes.extend(
            Change(f"{path}/{key}", "property-removed", True, f"property {key!r} removed")
            for key in sorted(set(old_props) - set(new_props))
        )
    for key in sorted(set(old_props) & set(new_props)):
        if isinstance(old_props[key], Mapping) and isinstance(new_props[key], Mapping):
            changes.extend(
                _compare_one_way(
                    cast("Mapping[str, Any]", old_props[key]),
                    cast("Mapping[str, Any]", new_props[key]),
                    f"{path}/{key}",
                )
            )
    old_enum = old.get("enum")
    new_enum = new.get("enum")
    if isinstance(old_enum, list) and isinstance(new_enum, list):
        removed = [v for v in cast("list[object]", old_enum) if v not in cast("list[object]", new_enum)]
        if removed:
            changes.append(Change(path, "enum-narrowed", True, f"enum values removed: {removed!r}"))
    return changes


def compare_schemas(
    old: Mapping[str, Any], new: Mapping[str, Any], check_direction: str = "input"
) -> list[Change]:
    """Compare ``old`` and ``new`` JSON schemas according to ``check_direction``."""
    if check_direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {sorted(DIRECTIONS)}")
    forward = _compare_one_way(old, new) if check_direction != "output" else []
    if check_direction == "input":
        return forward
    backward = [
        Change(c.path, c.rule, c.breaking, f"[output] {c.message}") for c in _compare_one_way(new, old)
    ]
    seen = {(c.path, c.rule, c.breaking) for c in forward}
    return forward + [c for c in backward if (c.path, c.rule, c.breaking) not in seen]
