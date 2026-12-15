"""Bridge to ``academici-ai-core`` primitives when installed, with safe offline compatibility."""

from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import Any

__all__ = [
    "canonical_module",
    "contracts_module",
]


def canonical_module() -> ModuleType | None:
    """Return ``ai_core.canonical`` when ``academici-ai-core`` is installed, else ``None``."""
    try:
        return import_module("ai_core.canonical")
    except ModuleNotFoundError:
        return None


def contracts_module() -> ModuleType | None:
    """Return ``ai_core.contracts`` when ``academici-ai-core`` is installed, else ``None``."""
    try:
        return import_module("ai_core.contracts")
    except ModuleNotFoundError:
        return None


def build_error_envelope(
    *,
    code: str,
    category: str,
    message: str,
    retryable: bool,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a v1 ``ErrorEnvelope`` dictionary, validating via ``ai_core.contracts`` when installed."""
    payload: dict[str, Any] = {
        "schema_version": "v1",
        "code": code,
        "category": category,
        "message": message,
        "retryable": retryable,
    }
    if details:
        payload["details"] = details
    contracts = contracts_module()
    if contracts is not None:
        envelope_cls = getattr(contracts, "ErrorEnvelope", None)
        code_enum = getattr(contracts, "ErrorCode", None)
        if envelope_cls is not None and code_enum is not None:
            try:
                code_enum(code)
            except ValueError:
                return payload
            return dict(envelope_cls.from_dict(payload).to_dict())
    return payload
