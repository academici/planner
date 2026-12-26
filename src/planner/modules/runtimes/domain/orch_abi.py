"""Shared PyO3 ABI loader and error translator for ``orch_native`` bridges."""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from typing import Any

from planner.kernel._orch_abi import (
    call_orch_fn as _call_orch_fn,
)
from planner.kernel._orch_abi import (
    load_orch_fn as _load_orch_fn,
)
from planner.kernel._orch_abi import (
    translate_orch_error,
)

__all__ = [
    "call_orch_fn",
    "load_orch_fn",
    "translate_orch_error",
]


def load_orch_fn(name: str) -> Callable[..., Any]:
    """Load callable ``orch_native.<name>``, failing closed with ``CapabilityUnavailable``."""
    return _load_orch_fn(name, loader=import_module)


def call_orch_fn(name: str, *args: Any, **kwargs: Any) -> Any:
    """Invoke ``orch_native.<name>(*args, **kwargs)`` with unified error translation."""
    return _call_orch_fn(name, *args, loader=import_module, **kwargs)
