"""Settings section of the extensions module."""

from __future__ import annotations

from collections.abc import Mapping

from planner.platform.config.registry import SectionValidatorFn

from .generated.settings import ExtensionsSettings

__all__ = ["SECTION_URN", "SECTION_URNS", "VALIDATORS", "VIEWS", "ExtensionsSettings"]

SECTION_URN = "urn:planner:settings:extensions:v1"
SECTION_URNS = (SECTION_URN,)
VIEWS: Mapping[str, type] = {"extensions": ExtensionsSettings}
VALIDATORS: Mapping[str, SectionValidatorFn] = {}
