"""Plugin manifest for ``planner.plugins`` (control-plane plugin contract).

A plugin distribution registers one ``PluginManifest`` per ``planner.plugins`` entry point.
Only the six control-plane ``ComponentKind`` values belong to ``planner.plugins``:
``stage_handler``, ``blob_backend``, ``event_sink``, ``exporter``, ``knowledge_source``, and
``research_source``. Host-side kinds (``runtime``, ``isolation``, ``check_runner``,
``secret_resolver``) belong to ``orch``, and client projectors (``integration_target``) belong
to ``skills``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from planner.kernel.clock import Clock

__all__ = [
    "CONTROL_PLANE_COMPONENT_KINDS",
    "PLUGIN_ID_PATTERN",
    "ComponentKind",
    "ComponentSpec",
    "PluginContext",
    "PluginManifest",
    "Side",
    "requires_planner_matches",
    "validate_manifest",
]

# "<publisher>.<name>"
PLUGIN_ID_PATTERN: Final = r"^[a-z0-9]+(\.[a-z0-9-]+)+$"
_PLUGIN_ID_RE: Final = re.compile(PLUGIN_ID_PATTERN)


class ComponentKind(StrEnum):
    """Closed set of control-plane component kinds supported by ``planner.plugins``."""

    STAGE_HANDLER = "stage_handler"
    BLOB_BACKEND = "blob_backend"
    EVENT_SINK = "event_sink"
    EXPORTER = "exporter"
    KNOWLEDGE_SOURCE = "knowledge_source"
    RESEARCH_SOURCE = "research_source"


CONTROL_PLANE_COMPONENT_KINDS: Final[frozenset[ComponentKind]] = frozenset(ComponentKind)


class Side(StrEnum):
    """Where a component is constructed: the host, the control plane or both."""

    HOST = "host"
    CONTROL_PLANE = "control_plane"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class PluginContext:
    """What a component factory receives; the plugin reads configuration only through ``config``."""

    plugin_id: str
    config: Callable[[], object]
    settings_view: type | None
    log: object
    schemas: object
    secrets: object
    clock: Clock


@dataclass(frozen=True, slots=True)
class ComponentSpec:
    kind: ComponentKind
    key: str
    side: Side
    factory: Callable[[PluginContext], object]
    schemas: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", ComponentKind(self.kind))
        object.__setattr__(self, "side", Side(self.side))
        if not isinstance(self.key, str) or not self.key:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("a component key is a non-empty string")
        if not callable(self.factory):
            raise TypeError("a component factory must be callable")
        object.__setattr__(self, "schemas", tuple(self.schemas))


@dataclass(frozen=True, slots=True)
class PluginManifest:
    id: str
    version: str
    plugin_api: int
    requires_planner: str
    title: str
    publisher: str
    components: tuple[ComponentSpec, ...]
    settings_schema: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "components", tuple(self.components))


def validate_manifest(
    manifest: PluginManifest,
    *,
    api_version: int = 1,
    planner_version: str | None = None,
) -> None:
    """Validate a ``PluginManifest`` against the ``planner.plugins`` contract."""
    if not isinstance(manifest, PluginManifest):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("manifest must be a PluginManifest")
    if _PLUGIN_ID_RE.fullmatch(manifest.id) is None:
        raise ValueError(f"invalid plugin id {manifest.id!r}")
    if manifest.plugin_api != api_version:
        raise ValueError(f"unsupported plugin_api {manifest.plugin_api!r}, expected {api_version}")
    if planner_version is not None and not requires_planner_matches(
        planner_version, manifest.requires_planner
    ):
        raise ValueError(
            f"planner version {planner_version!r} does not satisfy {manifest.requires_planner!r}"
        )
    seen: set[tuple[ComponentKind, str]] = set()
    for spec in manifest.components:
        if not isinstance(spec, ComponentSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("manifest components must be ComponentSpec instances")
        kind = ComponentKind(spec.kind)
        if kind not in CONTROL_PLANE_COMPONENT_KINDS:
            raise ValueError(f"unsupported component kind {spec.kind!r}")
        pair = (kind, spec.key)
        if pair in seen:
            raise ValueError(f"duplicate component {kind.value}:{spec.key}")
        seen.add(pair)


# -------------------------------------------------------------------- requires_planner (PEP 440, stdlib only)
_VERSION: Final = re.compile(
    r"v?(?P<release>[0-9]+(?:\.[0-9]+)*)(?:[-_.]?(?P<pre_l>a|b|rc)[-_.]?(?P<pre_n>[0-9]+))?"
    r"(?:[-_.]?post[-_.]?(?P<post>[0-9]+))?(?:[-_.]?dev[-_.]?(?P<dev>[0-9]+))?",
    re.IGNORECASE,
)
_CLAUSE: Final = re.compile(r"(?P<op>~=|===|==|!=|<=|>=|<|>)\s*(?P<version>[^\s,;]+)")
_PRE_RANK: Final = {"a": 0, "b": 1, "rc": 2}


@dataclass(frozen=True, slots=True, order=True)
class _Version:
    release: tuple[int, ...]
    pre: tuple[int, int]
    post: int
    dev: tuple[int, int]
    raw_release: tuple[int, ...] = field(compare=False)
    is_pre: bool = field(compare=False)
    is_post: bool = field(compare=False)


def _parse_version(text: str) -> _Version:
    found = _VERSION.fullmatch(text.strip())
    if found is None:
        raise ValueError(f"not a PEP 440 version: {text!r}")
    raw = tuple(int(part) for part in found["release"].split("."))
    release = raw
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    dev = None if found["dev"] is None else int(found["dev"])
    post = None if found["post"] is None else int(found["post"])
    if found["pre_l"] is not None:
        pre = (_PRE_RANK[found["pre_l"].lower()], int(found["pre_n"]))
    else:
        pre = (-1, 0) if dev is not None and post is None else (9, 0)
    return _Version(
        release,
        pre,
        -1 if post is None else post,
        (1, 0) if dev is None else (0, dev),
        raw,
        is_pre=found["pre_l"] is not None or dev is not None,
        is_post=post is not None,
    )


def _prefix(candidate: _Version, prefix: tuple[int, ...]) -> bool:
    padded = candidate.raw_release + (0,) * max(0, len(prefix) - len(candidate.raw_release))
    return padded[: len(prefix)] == prefix


def _clause(candidate: _Version, op: str, text: str) -> bool:
    if op in ("==", "!=") and text.endswith(".*"):
        return _prefix(candidate, tuple(int(part) for part in text[:-2].split("."))) == (op == "==")
    bound = _parse_version(text)
    same = candidate.release == bound.release
    if op == "~=":
        if len(bound.raw_release) < 2:
            raise ValueError("~= needs at least two release segments")
        return candidate >= bound and _prefix(candidate, bound.raw_release[:-1])
    if op == "==":
        return candidate == bound
    if op == "!=":
        return candidate != bound
    if op == "<=":
        return candidate <= bound
    if op == ">=":
        return candidate >= bound
    if op == "<":
        return candidate < bound and not (candidate.is_pre and not bound.is_pre and same)
    return candidate > bound and not (candidate.is_post and not bound.is_post and same)


def requires_planner_matches(version: str, specifier: str) -> bool:
    """``version`` matches the PEP 440 ``specifier`` of ``requires_planner``."""
    candidate = _parse_version(version)
    result = True
    for part in specifier.split(","):
        clause = _CLAUSE.fullmatch(part.strip())
        if clause is None:
            raise ValueError(f"not a PEP 440 specifier clause: {part.strip()!r}")
        if clause["op"] == "===":
            result = result and version.strip() == clause["version"]
        else:
            result = result and _clause(candidate, clause["op"], clause["version"])
    return result
