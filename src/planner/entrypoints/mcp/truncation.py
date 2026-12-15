"""Token-bounded response truncation and continuation receipts for planner MCP."""

from __future__ import annotations

import secrets
from collections import OrderedDict
from dataclasses import dataclass

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import NotFound
from planner.kernel.json_types import JsonObject, JsonValue

from . import protocol

__all__ = ["AuthoringReceipt", "AuthoringReceipts"]

_MAX_RECEIPTS = 128


@dataclass(frozen=True, slots=True)
class AuthoringReceipt:
    token: str
    tool: str
    arguments: JsonObject
    offset: int


class AuthoringReceipts:
    """Bounded continuation receipt store for oversized MCP tool responses."""

    def __init__(self, *, max_entries: int = _MAX_RECEIPTS) -> None:
        self._max = max_entries
        self._store: OrderedDict[str, AuthoringReceipt] = OrderedDict()

    def get(self, token: str) -> AuthoringReceipt:
        receipt = self._store.get(token)
        if receipt is None:
            raise NotFound(
                ErrorCode.NOT_FOUND, "Unknown or expired continuation receipt", details={"receipt": token}
            )
        self._store.move_to_end(token)
        return receipt

    def render(
        self,
        tool_name: str,
        arguments: JsonObject,
        payload: JsonValue,
        max_tokens: int,
        *,
        resume: AuthoringReceipt | None = None,
    ) -> JsonValue:
        char_budget = max(256, max_tokens * 4)
        encoded = protocol.json_text(payload)
        start = 0 if resume is None else resume.offset
        if start == 0 and len(encoded) <= char_budget:
            return payload
        chunk = encoded[start : start + char_budget]
        next_offset = start + len(chunk)
        has_more = next_offset < len(encoded)
        next_token: str | None = None
        if has_more:
            next_token = f"rcpt_{secrets.token_urlsafe(12)}"
            self._store[next_token] = AuthoringReceipt(
                token=next_token, tool=tool_name, arguments=dict(arguments), offset=next_offset
            )
            while len(self._store) > self._max:
                self._store.popitem(last=False)
        return {
            "truncated": True,
            "chunk": chunk,
            "offset": start,
            "total_chars": len(encoded),
            "next_receipt": next_token,
        }
