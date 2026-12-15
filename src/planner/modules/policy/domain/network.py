"""Network policy value types and host-pattern algebra for view rendering and subset checks.

Runtime host/URL policy evaluation and permission narrowing are delegated to ``orch-policy`` via PyO3.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

__all__ = [
    "FORGE_API_HOSTS",
    "NETWORK_MODE_ORDER",
    "REGISTRY_HOSTS",
    "NetworkLayer",
    "NetworkMode",
    "NetworkPolicy",
    "flatten_hosts",
    "host_matches",
    "intersect_patterns",
    "pattern_subsumes",
]


class NetworkMode(StrEnum):
    NONE = "none"
    ALLOWLIST = "allowlist"
    ANY = "any"


NETWORK_MODE_ORDER: dict[NetworkMode, int] = {
    NetworkMode.ANY: 0,
    NetworkMode.ALLOWLIST: 1,
    NetworkMode.NONE: 2,
}

REGISTRY_HOSTS: dict[str, tuple[str, ...]] = {
    "python": ("pypi.org", "files.pythonhosted.org"),
    "node": ("registry.npmjs.org",),
    "php": ("packagist.org", "repo.packagist.org"),
    "cargo": ("crates.io", "index.crates.io", "static.crates.io"),
    "go": ("proxy.golang.org", "sum.golang.org"),
    "ruby": ("rubygems.org", "index.rubygems.org"),
    "brew": ("formulae.brew.sh", "ghcr.io"),
    "dart": ("pub.dev",),
    "jvm": ("repo.maven.apache.org", "plugins.gradle.org"),
}
FORGE_API_HOSTS: Final[Mapping[str, str]] = MappingProxyType({"gh": "api.github.com", "glab": "gitlab.com"})


@dataclass(frozen=True, slots=True)
class NetworkPolicy:
    mode: NetworkMode
    hosts: tuple[frozenset[str], ...]

    def allows(self, host: str, port: int | None) -> bool:
        if self.mode is NetworkMode.NONE:
            return False
        if self.mode is NetworkMode.ANY:
            return True
        return bool(self.hosts) and all(
            any(host_matches(pattern, host, port) for pattern in hosts) for hosts in self.hosts
        )


@dataclass(frozen=True, slots=True)
class NetworkLayer:
    mode: NetworkMode | None = None
    hosts: frozenset[str] | None = None  # explicit empty list: no host at all


def _split(pattern: str) -> tuple[str, int | None]:
    lowered = pattern.lower()
    if lowered.startswith("["):
        host, sep, rest = lowered[1:].partition("]")
        if sep:
            if not rest:
                return host, None
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
        return lowered, None
    if lowered.count(":") > 1:
        return lowered, None
    name, sep, port = lowered.rpartition(":")
    if sep and port.isdigit():
        return name, int(port)
    return lowered, None


def _format_host_port(name: str, port: int | None) -> str:
    if port is None:
        return name
    return f"[{name}]:{port}" if ":" in name else f"{name}:{port}"


def host_matches(pattern: str, host: str, port: int | None) -> bool:
    name, wanted = _split(pattern)
    host = host.lower().strip("[]").rstrip(".")
    if wanted is not None and wanted != port:
        return False
    if name.startswith("*."):
        return host.endswith(name[1:]) and len(host) > len(name) - 1
    return host == name


def _name_meet(a: str, b: str) -> str | None:
    if not a.startswith("*.") and not b.startswith("*."):
        return a if a == b else None
    if a.startswith("*.") and b.startswith("*."):
        if a.endswith(b[1:]) or a == b:
            return a
        return b if b.endswith(a[1:]) else None
    wild, exact = (a, b) if a.startswith("*.") else (b, a)
    return exact if host_matches(wild, exact, None) else None


def intersect_patterns(a: str, b: str) -> str | None:
    """The single pattern matching exactly what both match, or ``None`` when they share nothing."""
    name_a, port_a = _split(a)
    name_b, port_b = _split(b)
    if port_a is not None and port_b is not None and port_a != port_b:
        return None
    name = _name_meet(name_a, name_b)
    if name is None:
        return None
    port = port_a if port_a is not None else port_b
    return _format_host_port(name, port)


def flatten_hosts(hosts: tuple[frozenset[str], ...]) -> frozenset[str]:
    """One host list equivalent to the conjunction (an empty conjunction is the empty list)."""
    if not hosts:
        return frozenset()
    result = set(hosts[0])
    for other in hosts[1:]:
        result = {meet for a in result for b in other if (meet := intersect_patterns(a, b)) is not None}
    return frozenset(result)


def pattern_subsumes(outer: str, inner: str) -> bool:
    """Every request matched by ``inner`` is matched by ``outer``."""
    return intersect_patterns(outer, inner) == _normal(inner)


def _normal(pattern: str) -> str:
    name, port = _split(pattern)
    return _format_host_port(name, port)
