"""Leaf CLI command group types (prevents commands/__init__ <-> subcommand import cycles)."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass

__all__ = ["CommandGroup", "SubParsers"]

type SubParsers = argparse._SubParsersAction[argparse.ArgumentParser]  # pyright: ignore[reportPrivateUsage]


@dataclass(frozen=True, slots=True)
class CommandGroup:
    name: str
    help: str
    register: Callable[[SubParsers], None]
    requires_backend: bool = True
    order: int = 50
