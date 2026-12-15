"""Quarantine entries for extensions resources."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from planner.kernel.ids import PrincipalId, ResourceVersionId
    from planner.kernel.json_types import JsonObject

__all__ = ["QuarantineEntry"]


@dataclass(frozen=True, slots=True)
class QuarantineEntry:
    version_id: ResourceVersionId
    reason: str
    report: JsonObject
    created_by: PrincipalId
    created_at: datetime
