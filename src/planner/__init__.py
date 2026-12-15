"""Provider-neutral project planner control plane for ``academici/planner``."""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import orch_compat, sdk

try:
    __version__: str = version("academici-planner")
except PackageNotFoundError:
    __version__ = "0.1.0"

__all__ = ["__version__", "orch_compat", "sdk"]


def __getattr__(name: str) -> Any:
    if name in {"sdk", "orch_compat"}:
        return import_module(f"planner.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
