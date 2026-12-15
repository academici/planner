"""Settings section of the policy module: typed view and section validators."""

from __future__ import annotations

from collections.abc import Mapping

from planner.platform.config.registry import SectionValidatorFn

from .generated.settings import PolicySettings

__all__ = ["SECTION_URN", "SECTION_URNS", "VALIDATORS", "VIEWS", "PolicySettings"]

SECTION_URN = "urn:planner:settings:policy:v1"
SECTION_URNS = (SECTION_URN,)
VIEWS: Mapping[str, type] = {"policy": PolicySettings}
VALIDATORS: Mapping[str, SectionValidatorFn] = {}
