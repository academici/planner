"""Bridge to ``academici-ai-core`` primitives when installed, with safe offline compatibility."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from importlib import import_module
from types import ModuleType
from typing import Any

__all__ = [
    "build_error_envelope",
    "canonical_module",
    "contracts_module",
]

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_MAX_MESSAGE_LEN = 1000
_MAX_DETAIL_KEY_LEN = 64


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


def _sanitize_str(value: str) -> str:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    return value


def _normalize_message(message: str, code: str) -> str:
    cleaned = _sanitize_str(message)
    if not cleaned:
        cleaned = _sanitize_str(code) or "error"
    if len(cleaned) > _MAX_MESSAGE_LEN:
        return cleaned[: _MAX_MESSAGE_LEN - 3] + "..."
    return cleaned


def _normalize_detail_key(raw_key: object, existing: Mapping[str, object]) -> str:
    key = _sanitize_str(str(raw_key)) or "_"
    if len(key) > _MAX_DETAIL_KEY_LEN:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
        key = f"{key[: _MAX_DETAIL_KEY_LEN - 9]}_{digest}"
    if key not in existing:
        return key
    suffix = 1
    while True:
        tag = f"_{suffix}"
        candidate = f"{key[: _MAX_DETAIL_KEY_LEN - len(tag)]}{tag}"
        if candidate not in existing:
            return candidate
        suffix += 1


def _normalize_detail_value(value: object) -> str | int | bool | None:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if _I64_MIN <= value <= _I64_MAX else str(value)
    if isinstance(value, str):
        return _sanitize_str(value)
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        encoded = str(value)
    return _sanitize_str(encoded)


def _normalize_details(details: Mapping[str, Any] | None) -> dict[str, str | int | bool | None] | None:
    if not details:
        return None
    normalized: dict[str, str | int | bool | None] = {}
    for raw_key, raw_value in details.items():
        key = _normalize_detail_key(raw_key, normalized)
        normalized[key] = _normalize_detail_value(raw_value)
    return normalized


def build_error_envelope(
    *,
    code: str,
    category: str,
    message: str,
    retryable: bool,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a v1 ``ErrorEnvelope`` dictionary, validating via ``ai_core.contracts`` when installed."""
    code_str = _sanitize_str(code)
    category_str = _sanitize_str(category)
    payload: dict[str, Any] = {
        "schema_version": "v1",
        "code": code_str,
        "category": category_str,
        "message": _normalize_message(message, code_str),
        "retryable": bool(retryable),
    }
    normalized_details = _normalize_details(details)
    if normalized_details is not None:
        payload["details"] = normalized_details
    contracts = contracts_module()
    if contracts is not None:
        envelope_cls = getattr(contracts, "ErrorEnvelope", None)
        code_enum = getattr(contracts, "ErrorCode", None)
        category_enum = getattr(contracts, "ErrorCategory", None)
        if envelope_cls is not None and code_enum is not None and category_enum is not None:
            try:
                code_enum(code_str)
                category_enum(category_str)
            except ValueError:
                return payload
            return dict(envelope_cls.from_dict(payload).to_dict())
    return payload
