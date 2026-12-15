# generated from urn:planner:settings:extensions:v1
# pyright: reportPrivateUsage=false, reportMissingTypeArgument=false
# pyright: reportInvalidTypeForm=false, reportAttributeAccessIssue=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false, reportUnknownMemberType=false, reportOperatorIssue=false
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Self

from planner.kernel.generated._codec import from_settings, record_from_json, record_to_json

__all__ = [
    "ExtensionsCompatOnIncompatible",
    "ExtensionsCompatSettings",
    "ExtensionsPacksSettings",
    "ExtensionsResourcesSettings",
    "ExtensionsSettings",
]


class ExtensionsCompatOnIncompatible(StrEnum):
    QUARANTINE = "quarantine"
    REFUSE = "refuse"


_SPEC_ExtensionsCompatOnIncompatible = ("literal", (), ("quarantine", "refuse"), ())
_JSON_MODE_ExtensionsCompatOnIncompatible = False


@dataclass(frozen=True, slots=True)
class ExtensionsCompatSettings:
    on_incompatible: ExtensionsCompatOnIncompatible
    allowed_licenses: tuple[str, ...]
    max_skill_tokens: int
    max_steering_tokens: int
    extra_known_tools: tuple[str, ...]
    SCHEMA_URN: ClassVar[str] = "urn:planner:settings:extensions:v1"
    _FIELDS: ClassVar[tuple]
    SECTION: ClassVar[str] = "extensions"

    @classmethod
    def from_settings(cls, values: Mapping[str, Any]) -> Self:
        return from_settings(cls, values)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ExtensionsCompatSettings._FIELDS = (
    (
        "on_incompatible",
        "on_incompatible",
        ("ref", (), (), ("planner.modules.extensions.generated.settings", "ExtensionsCompatOnIncompatible")),
        True,
        "quarantine",
        True,
        "extensions.compat.on_incompatible",
    ),
    (
        "allowed_licenses",
        "allowed_licenses",
        ("array", (("str", (), (), ()),), (), ()),
        True,
        [
            "Apache-2.0",
            "BSD-2-Clause",
            "BSD-3-Clause",
            "CC-BY-4.0",
            "CC0-1.0",
            "ISC",
            "MIT",
            "MPL-2.0",
            "Unlicense",
        ],
        False,
        "extensions.compat.allowed_licenses",
    ),
    (
        "max_skill_tokens",
        "max_skill_tokens",
        ("int", (), (), ()),
        True,
        8000,
        True,
        "extensions.compat.max_skill_tokens",
    ),
    (
        "max_steering_tokens",
        "max_steering_tokens",
        ("int", (), (), ()),
        True,
        2000,
        True,
        "extensions.compat.max_steering_tokens",
    ),
    (
        "extra_known_tools",
        "extra_known_tools",
        ("array", (("str", (), (), ()),), (), ()),
        True,
        [],
        True,
        "extensions.compat.extra_known_tools",
    ),
)
_SPEC_ExtensionsCompatSettings = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.settings", "ExtensionsCompatSettings"),
)
_JSON_MODE_ExtensionsCompatSettings = False


@dataclass(frozen=True, slots=True)
class ExtensionsPacksSettings:
    enabled: tuple[str, ...]
    versions: Mapping[str, str]
    priority: Mapping[str, int]
    SCHEMA_URN: ClassVar[str] = "urn:planner:settings:extensions:v1"
    _FIELDS: ClassVar[tuple]
    SECTION: ClassVar[str] = "extensions"

    @classmethod
    def from_settings(cls, values: Mapping[str, Any]) -> Self:
        return from_settings(cls, values)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ExtensionsPacksSettings._FIELDS = (
    (
        "enabled",
        "enabled",
        ("array", (("str", (), (), ()),), (), ()),
        True,
        ["core"],
        False,
        "extensions.packs.enabled",
    ),
    (
        "versions",
        "versions",
        ("map", (("str", (), (), ()),), (), ()),
        True,
        {},
        False,
        "extensions.packs.versions",
    ),
    (
        "priority",
        "priority",
        ("map", (("int", (), (), ()),), (), ()),
        True,
        {},
        False,
        "extensions.packs.priority",
    ),
)
_SPEC_ExtensionsPacksSettings = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.settings", "ExtensionsPacksSettings"),
)
_JSON_MODE_ExtensionsPacksSettings = False


@dataclass(frozen=True, slots=True)
class ExtensionsResourcesSettings:
    pinned: Mapping[str, str]
    SCHEMA_URN: ClassVar[str] = "urn:planner:settings:extensions:v1"
    _FIELDS: ClassVar[tuple]
    SECTION: ClassVar[str] = "extensions"

    @classmethod
    def from_settings(cls, values: Mapping[str, Any]) -> Self:
        return from_settings(cls, values)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ExtensionsResourcesSettings._FIELDS = (
    (
        "pinned",
        "pinned",
        ("map", (("str", (), (), ()),), (), ()),
        True,
        {},
        False,
        "extensions.resources.pinned",
    ),
)
_SPEC_ExtensionsResourcesSettings = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.settings", "ExtensionsResourcesSettings"),
)
_JSON_MODE_ExtensionsResourcesSettings = False


@dataclass(frozen=True, slots=True)
class ExtensionsSettings:
    compat: ExtensionsCompatSettings
    packs: ExtensionsPacksSettings
    resources: ExtensionsResourcesSettings
    role_profiles: Mapping[str, str]
    SCHEMA_URN: ClassVar[str] = "urn:planner:settings:extensions:v1"
    _FIELDS: ClassVar[tuple]
    SECTION: ClassVar[str] = "extensions"

    @classmethod
    def from_settings(cls, values: Mapping[str, Any]) -> Self:
        return from_settings(cls, values)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ExtensionsSettings._FIELDS = (
    (
        "compat",
        "compat",
        ("ref", (), (), ("planner.modules.extensions.generated.settings", "ExtensionsCompatSettings")),
        True,
        None,
        False,
        "",
    ),
    (
        "packs",
        "packs",
        ("ref", (), (), ("planner.modules.extensions.generated.settings", "ExtensionsPacksSettings")),
        True,
        None,
        False,
        "",
    ),
    (
        "resources",
        "resources",
        ("ref", (), (), ("planner.modules.extensions.generated.settings", "ExtensionsResourcesSettings")),
        True,
        None,
        False,
        "",
    ),
    (
        "role_profiles",
        "role_profiles",
        ("map", (("str", (), (), ()),), (), ()),
        True,
        {},
        False,
        "extensions.role_profiles",
    ),
)
_SPEC_ExtensionsSettings = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.settings", "ExtensionsSettings"),
)
_JSON_MODE_ExtensionsSettings = False
