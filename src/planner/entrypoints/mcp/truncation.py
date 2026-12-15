"""Token-bounded response truncation and continuation receipts for planner MCP."""

from __future__ import annotations

import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import NotFound
from planner.kernel.ids import PrincipalId
from planner.kernel.json_types import JsonObject, JsonValue

from . import protocol

__all__ = ["AuthoringReceipt", "AuthoringReceipts"]

_MAX_RECEIPTS = 256


@dataclass(frozen=True, slots=True)
class AuthoringReceipt:
    """Immutable snapshot continuation receipt bound to tool, caller principal, and assignment."""

    token: str
    tool: str
    encoded: str
    offset: int
    assignment_id: UUID | None = None
    principal_id: PrincipalId | None = None


class AuthoringReceipts:
    """Thread-safe bounded continuation receipt store for oversized MCP tool responses.

    Stores the rendered JSON text snapshot so ``planner_fetch`` never re-invokes the
    originating tool handler (preventing duplicate side effects and offset drift).
    """

    def __init__(self, *, max_entries: int = _MAX_RECEIPTS) -> None:
        self._max = max_entries
        self._lock = threading.RLock()
        self._store: OrderedDict[str, AuthoringReceipt] = OrderedDict()

    def get(
        self,
        token: str,
        *,
        assignment_id: UUID | None = None,
        principal_id: PrincipalId | None = None,
    ) -> AuthoringReceipt:
        with self._lock:
            receipt = self._store.get(token)
            if receipt is None:
                raise NotFound(
                    ErrorCode.NOT_FOUND,
                    "Unknown or expired continuation receipt",
                    details={"receipt": token},
                )
            if receipt.assignment_id != assignment_id or (
                receipt.principal_id is not None
                and principal_id is not None
                and receipt.principal_id != principal_id
            ):
                raise NotFound(
                    ErrorCode.NOT_FOUND,
                    "Unknown or expired continuation receipt",
                    details={"receipt": token},
                )
            self._store.move_to_end(token)
            return receipt

    def _slice_encoded(
        self,
        *,
        tool_name: str,
        encoded: str,
        start: int,
        max_tokens: int,
        assignment_id: UUID | None,
        principal_id: PrincipalId | None,
    ) -> JsonObject:
        char_budget = max(256, max_tokens * 4)
        chunk = encoded[start : start + char_budget]
        next_offset = start + len(chunk)
        has_more = next_offset < len(encoded)
        next_token: str | None = None
        if has_more:
            next_token = f"rcpt_{secrets.token_urlsafe(12)}"
            with self._lock:
                self._store[next_token] = AuthoringReceipt(
                    token=next_token,
                    tool=tool_name,
                    encoded=encoded,
                    offset=next_offset,
                    assignment_id=assignment_id,
                    principal_id=principal_id,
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

    def render(
        self,
        tool_name: str,
        arguments: JsonObject,
        payload: JsonValue,
        max_tokens: int,
        *,
        resume: AuthoringReceipt | None = None,
        assignment_id: UUID | None = None,
        principal_id: PrincipalId | None = None,
    ) -> JsonValue:
        del arguments
        if resume is not None:
            return self.fetch_next(resume, max_tokens)
        char_budget = max(256, max_tokens * 4)
        encoded = protocol.json_text(payload)
        if len(encoded) <= char_budget:
            return payload
        return self._slice_encoded(
            tool_name=tool_name,
            encoded=encoded,
            start=0,
            max_tokens=max_tokens,
            assignment_id=assignment_id,
            principal_id=principal_id,
        )

    def fetch_next(self, receipt: AuthoringReceipt, max_tokens: int) -> JsonObject:
        """Serve the next chunk from an immutable receipt snapshot without re-running the tool."""
        return self._slice_encoded(
            tool_name=receipt.tool,
            encoded=receipt.encoded,
            start=receipt.offset,
            max_tokens=max_tokens,
            assignment_id=receipt.assignment_id,
            principal_id=receipt.principal_id,
        )
