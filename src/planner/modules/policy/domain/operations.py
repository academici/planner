"""Operation table value types, task authority, and path facts.

Operation evaluation and narrowing are delegated to ``orch-policy`` via PyO3.
"""

from __future__ import annotations

import fnmatch
import posixpath
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from .paths import PathRule, PathScope
from .tool_intent import RiskClass

__all__ = [
    "INTERACTIVE_AUTHORITY_DELETE_SCOPE",
    "RISK_ORDER",
    "AccessCapability",
    "OperationDecision",
    "OperationName",
    "OperationRule",
    "PathFacts",
    "PathOrigin",
    "Requirement",
    "SnapshotPathFacts",
    "StaticPathFacts",
    "TaskAuthority",
    "rule_from_decision",
]


class OperationName(StrEnum):
    MODIFY_WRITE_SET = "modify_write_set"
    MODIFY_OUTSIDE_WRITE_SET = "modify_outside_write_set"
    DELETE_TRACKED = "delete_tracked"
    DELETE_OWN_UNTRACKED = "delete_own_untracked"
    DELETE_FOREIGN_UNTRACKED = "delete_foreign_untracked"
    MODIFY_GIT_DIR = "modify_git_dir"
    GIT_DISCARD = "git_discard"
    GIT_PUSH = "git_push"
    GIT_FORCE_PUSH = "git_force_push"
    FORGE_WRITE = "forge_write"
    RELEASE_PUBLISH = "release_publish"
    SECRETS_ACCESS = "secrets_access"
    DOCKER_SOCKET = "docker_socket"
    EXTERNAL_SERVICES = "external_services"


class OperationDecision(StrEnum):
    ALLOW = "allow"
    WARN = "warn"
    ASK = "ask"
    TASK_AUTHORITY = "task_authority"
    CAPABILITY = "capability"
    INTENT = "intent"
    DENY = "deny"


class Requirement(StrEnum):
    ASK = "ask"
    TASK_AUTHORITY = "task_authority"
    INTENT = "intent"


class AccessCapability(StrEnum):
    SECRETS = "secrets"
    DOCKER_SOCKET = "docker_socket"
    EXTERNAL_SERVICES = "external_services"


class PathOrigin(StrEnum):
    TRACKED = "tracked"
    OWN_UNTRACKED = "own_untracked"
    FOREIGN_UNTRACKED = "foreign_untracked"
    IGNORED = "ignored"
    ABSENT = "absent"
    GIT_INTERNAL = "git_internal"


RISK_ORDER: dict[RiskClass, int] = {
    RiskClass.LOW: 0,
    RiskClass.MEDIUM: 1,
    RiskClass.HIGH: 2,
    RiskClass.CRITICAL: 3,
}


@dataclass(frozen=True, slots=True)
class OperationRule:
    deny: bool = False
    requires: frozenset[Requirement] = frozenset()
    capabilities: frozenset[AccessCapability] = frozenset()
    warn: bool = False
    risk: RiskClass | None = None


def rule_from_decision(
    decision: OperationDecision, *, capability: AccessCapability | None = None, risk: RiskClass | None = None
) -> OperationRule:
    """One profile row; ``capability`` is required exactly for the ``capability`` decision."""
    if (decision is OperationDecision.CAPABILITY) != (capability is not None):
        raise ValueError("capability is given exactly for the capability decision")
    rules = {
        OperationDecision.ALLOW: OperationRule(),
        OperationDecision.WARN: OperationRule(warn=True),
        OperationDecision.ASK: OperationRule(requires=frozenset({Requirement.ASK})),
        OperationDecision.TASK_AUTHORITY: OperationRule(requires=frozenset({Requirement.TASK_AUTHORITY})),
        OperationDecision.INTENT: OperationRule(requires=frozenset({Requirement.INTENT})),
        OperationDecision.DENY: OperationRule(deny=True),
    }
    base = OperationRule(capabilities=frozenset({capability})) if capability is not None else rules[decision]
    return OperationRule(base.deny, base.requires, base.capabilities, base.warn, risk)


@dataclass(frozen=True, slots=True)
class TaskAuthority:
    write_scope: tuple[PathRule, ...] | None  # None: the task declared no write scope
    delete_scope: tuple[PathRule, ...]
    operations: frozenset[OperationName]
    capabilities: frozenset[AccessCapability]


INTERACTIVE_AUTHORITY_DELETE_SCOPE = (PathRule(PathScope.WORKTREE, "**"),)


class PathFacts(Protocol):
    """Facts about checkout paths supplied by host gateways or ``StaticPathFacts``."""

    def resolve(self, path: str, cwd: str) -> str: ...
    def is_null_device(self, path: str) -> bool: ...
    def origins(self, path: str) -> frozenset[PathOrigin]: ...
    def expand(self, pattern: str, cwd: str) -> tuple[str, ...] | None: ...
    def deletion_entries(self, path: str) -> Iterable[str]: ...


class SnapshotPathFacts(PathFacts, Protocol):
    """A ``PathFacts`` provider capable of producing a complete ``StaticPathFacts`` snapshot for Rust."""

    def snapshot(self) -> StaticPathFacts: ...


_UNKNOWN_ORIGINS = frozenset({PathOrigin.TRACKED, PathOrigin.FOREIGN_UNTRACKED})


@dataclass(frozen=True, slots=True)
class StaticPathFacts:
    """Observed facts as data (``observed_origins``, tests); unknown paths fail closed."""

    origins_by_path: Mapping[str, frozenset[PathOrigin]] = field(
        default_factory=dict[str, frozenset[PathOrigin]]
    )
    links: Mapping[str, str] = field(default_factory=dict[str, str])  # symlink path -> absolute target
    home: str | None = None
    max_glob_matches: int = 1000
    verified_null_device: bool = False

    def is_null_device(self, path: str) -> bool:
        return self.verified_null_device and path == "/dev/null" and self.resolve(path, "/") == path

    def resolve(self, path: str, cwd: str) -> str:
        if self.home is not None and (path == "~" or path.startswith("~/")):
            path = self.home + path[1:]
        joined = posixpath.normpath(posixpath.join(cwd or "/", path))
        for _ in range(40):
            for link, target in sorted(self.links.items(), key=lambda item: -len(item[0])):
                if joined == link or joined.startswith(link.rstrip("/") + "/"):
                    joined = posixpath.normpath(target + joined[len(link.rstrip("/")) :])
                    break
            else:
                return joined
        return joined

    def origins(self, path: str) -> frozenset[PathOrigin]:
        known = self.origins_by_path.get(path)
        if known is not None:
            return known
        below = [
            origins
            for name, origins in self.origins_by_path.items()
            if name.startswith(path.rstrip("/") + "/")
        ]
        if below:
            return frozenset[PathOrigin]().union(*below)
        return _UNKNOWN_ORIGINS

    def expand(self, pattern: str, cwd: str) -> tuple[str, ...] | None:
        absolute = posixpath.normpath(posixpath.join(cwd or "/", pattern))
        found = tuple(sorted(name for name in self.origins_by_path if fnmatch.fnmatchcase(name, absolute)))
        return None if len(found) > self.max_glob_matches else found

    def deletion_entries(self, path: str) -> Iterable[str]:
        return (name for name in self.origins_by_path if name.startswith(path.rstrip("/") + "/"))

    def snapshot(self) -> StaticPathFacts:
        return self
