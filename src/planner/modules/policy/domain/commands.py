"""Command policy value types (evaluation and narrowing are delegated to ``orch-policy`` via PyO3)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "COMMAND_MODE_ORDER",
    "CommandMode",
    "CommandPolicy",
    "CommandRule",
    "CommandsLayer",
]


class CommandMode(StrEnum):
    NONE = "none"
    ALLOWLIST = "allowlist"
    DENYLIST = "denylist"


COMMAND_MODE_ORDER: dict[CommandMode, int] = {
    CommandMode.DENYLIST: 0,
    CommandMode.ALLOWLIST: 1,
    CommandMode.NONE: 2,
}


@dataclass(frozen=True, slots=True)
class CommandRule:
    program: str
    subcommands: frozenset[str] | None  # None: any; "sub" first positional; "noun:verb" / "*:verb" two


@dataclass(frozen=True, slots=True)
class CommandPolicy:
    mode: CommandMode
    allow: tuple[CommandRule, ...]
    deny_patterns: tuple[str, ...]
    ask_patterns: tuple[str, ...]
    inline_interpreters: frozenset[str]
    trust_inline_interpreters: bool

    def rule(self, program: str) -> CommandRule | None:
        return next((rule for rule in self.allow if rule.program == program), None)


@dataclass(frozen=True, slots=True)
class CommandsLayer:
    """The command part of a permission layer; ``None`` fields do not narrow."""

    mode: CommandMode | None = None
    allow: tuple[CommandRule, ...] | None = None  # a program list implies an allowlist restriction
    deny_patterns: tuple[str, ...] = ()
    ask_patterns: tuple[str, ...] = ()
    inline_interpreters: frozenset[str] = frozenset()
    trust_inline_interpreters: bool | None = None
