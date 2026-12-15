# generated from urn:planner:extensions:event:*:v1
# pyright: reportPrivateUsage=false, reportMissingTypeArgument=false
# pyright: reportInvalidTypeForm=false, reportAttributeAccessIssue=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false, reportUnknownMemberType=false, reportOperatorIssue=false
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Literal, Self
from uuid import UUID

from planner.kernel.generated._codec import record_from_json, record_to_json

__all__ = [
    "PackInstalled",
    "PackTrust",
    "PackVersionUninstalled",
    "ResourceKind",
    "ResourceQuarantined",
    "ResourceReleased",
    "ResourceVersionAdded",
    "pack_trust_from_json",
    "pack_trust_to_json",
    "resource_kind_from_json",
    "resource_kind_to_json",
]


class PackTrust(StrEnum):
    BUILTIN = "builtin"
    OPERATOR = "operator"
    THIRD_PARTY = "third_party"


_SPEC_PackTrust = ("literal", (), ("builtin", "operator", "third_party"), ())
_JSON_MODE_PackTrust = False


def pack_trust_from_json(data: Any) -> PackTrust:
    return PackTrust(data)


def pack_trust_to_json(data: PackTrust) -> Any:
    return PackTrust(data).value


class ResourceKind(StrEnum):
    SKILL = "skill"
    STEERING = "steering"
    AGENT_PROFILE = "agent_profile"
    WORKFLOW = "workflow"
    PLAN_TEMPLATE = "plan_template"
    PROMPT_BLOCK = "prompt_block"
    INTEGRATION_BUNDLE = "integration_bundle"
    RUNTIME_CATALOG = "runtime_catalog"
    MODEL_GUIDELINE = "model_guideline"


_SPEC_ResourceKind = (
    "literal",
    (),
    (
        "skill",
        "steering",
        "agent_profile",
        "workflow",
        "plan_template",
        "prompt_block",
        "integration_bundle",
        "runtime_catalog",
        "model_guideline",
    ),
    (),
)
_JSON_MODE_ResourceKind = False


def resource_kind_from_json(data: Any) -> ResourceKind:
    return ResourceKind(data)


def resource_kind_to_json(data: ResourceKind) -> Any:
    return ResourceKind(data).value


@dataclass(frozen=True, slots=True)
class PackInstalled:
    pack_id: UUID
    pack_version_id: UUID
    slug: str
    version: str
    digest: str
    trust: PackTrust
    resource_count: int
    quarantined_count: int
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:event:pack-installed:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PackInstalled._FIELDS = (
    ("pack_id", "pack_id", ("uuid", (), (), ()), True, None, False, ""),
    ("pack_version_id", "pack_version_id", ("uuid", (), (), ()), True, None, False, ""),
    ("slug", "slug", ("str", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("digest", "digest", ("str", (), (), ()), True, None, False, ""),
    (
        "trust",
        "trust",
        ("ref", (), (), ("planner.modules.extensions.generated.events", "PackTrust")),
        True,
        None,
        False,
        "",
    ),
    ("resource_count", "resource_count", ("int", (), (), ()), True, None, False, ""),
    ("quarantined_count", "quarantined_count", ("int", (), (), ()), True, None, False, ""),
)
_SPEC_PackInstalled = ("record", (), (), ("planner.modules.extensions.generated.events", "PackInstalled"))
_JSON_MODE_PackInstalled = False


@dataclass(frozen=True, slots=True)
class PackVersionUninstalled:
    pack_id: UUID
    pack_version_id: UUID
    slug: str
    version: str
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:event:pack-version-uninstalled:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PackVersionUninstalled._FIELDS = (
    ("pack_id", "pack_id", ("uuid", (), (), ()), True, None, False, ""),
    ("pack_version_id", "pack_version_id", ("uuid", (), (), ()), True, None, False, ""),
    ("slug", "slug", ("str", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
)
_SPEC_PackVersionUninstalled = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.events", "PackVersionUninstalled"),
)
_JSON_MODE_PackVersionUninstalled = False


@dataclass(frozen=True, slots=True)
class ResourceQuarantined:
    resource_version_id: UUID
    kind: ResourceKind
    key: str
    reason_kind: Literal["compat", "manual"]
    reasons: tuple[str, ...]
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:event:resource-quarantined:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourceQuarantined._FIELDS = (
    ("resource_version_id", "resource_version_id", ("uuid", (), (), ()), True, None, False, ""),
    (
        "kind",
        "kind",
        ("ref", (), (), ("planner.modules.extensions.generated.events", "ResourceKind")),
        True,
        None,
        False,
        "",
    ),
    ("key", "key", ("str", (), (), ()), True, None, False, ""),
    ("reason_kind", "reason_kind", ("literal", (), ("compat", "manual"), ()), True, None, False, ""),
    ("reasons", "reasons", ("array", (("str", (), (), ()),), (), ()), True, None, False, ""),
)
_SPEC_ResourceQuarantined = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.events", "ResourceQuarantined"),
)
_JSON_MODE_ResourceQuarantined = False


@dataclass(frozen=True, slots=True)
class ResourceReleased:
    resource_version_id: UUID
    kind: ResourceKind
    key: str
    released_by: UUID
    reason: str
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:event:resource-released:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourceReleased._FIELDS = (
    ("resource_version_id", "resource_version_id", ("uuid", (), (), ()), True, None, False, ""),
    (
        "kind",
        "kind",
        ("ref", (), (), ("planner.modules.extensions.generated.events", "ResourceKind")),
        True,
        None,
        False,
        "",
    ),
    ("key", "key", ("str", (), (), ()), True, None, False, ""),
    ("released_by", "released_by", ("uuid", (), (), ()), True, None, False, ""),
    ("reason", "reason", ("str", (), (), ()), True, None, False, ""),
)
_SPEC_ResourceReleased = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.events", "ResourceReleased"),
)
_JSON_MODE_ResourceReleased = False


@dataclass(frozen=True, slots=True)
class ResourceVersionAdded:
    resource_version_id: UUID
    resource_id: UUID
    kind: ResourceKind
    key: str
    version: str
    digest: str
    pack_version_id: UUID
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:event:resource-version-added:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourceVersionAdded._FIELDS = (
    ("resource_version_id", "resource_version_id", ("uuid", (), (), ()), True, None, False, ""),
    ("resource_id", "resource_id", ("uuid", (), (), ()), True, None, False, ""),
    (
        "kind",
        "kind",
        ("ref", (), (), ("planner.modules.extensions.generated.events", "ResourceKind")),
        True,
        None,
        False,
        "",
    ),
    ("key", "key", ("str", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("digest", "digest", ("str", (), (), ()), True, None, False, ""),
    ("pack_version_id", "pack_version_id", ("uuid", (), (), ()), True, None, False, ""),
)
_SPEC_ResourceVersionAdded = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.events", "ResourceVersionAdded"),
)
_JSON_MODE_ResourceVersionAdded = False
