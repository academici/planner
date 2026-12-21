"""CLI command group registry (planner-owned groups only; no skills or SKM presets)."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass

__all__ = ["GROUPS", "CommandGroup", "SubParsers", "register_all"]

type SubParsers = argparse._SubParsersAction[argparse.ArgumentParser]  # pyright: ignore[reportPrivateUsage]


@dataclass(frozen=True, slots=True)
class CommandGroup:
    name: str
    help: str
    register: Callable[[SubParsers], None]
    requires_backend: bool = True
    order: int = 50


def _collect_groups() -> tuple[CommandGroup, ...]:
    from . import adhoc, config_ops, db, doctor, inbox, instances, plans, projects, research, runs, serve

    all_groups = [
        *plans.GROUPS,
        *instances.GROUPS,
        *projects.GROUPS,
        *research.GROUPS,
        *runs.GROUPS,
        *inbox.GROUPS,
        *db.GROUPS,
        *serve.GROUPS,
        *doctor.GROUPS,
        *adhoc.GROUPS,
        *config_ops.GROUPS,
    ]
    return tuple(sorted(all_groups, key=lambda g: (g.order, g.name)))


GROUPS: tuple[CommandGroup, ...] = _collect_groups()


def register_all(subparsers: SubParsers) -> None:
    """Register every planner CLI command group."""
    for group in GROUPS:
        group.register(subparsers)
