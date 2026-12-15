# generated from urn:planner:extensions:view:*:v1
# pyright: reportPrivateUsage=false, reportMissingTypeArgument=false
# pyright: reportInvalidTypeForm=false, reportAttributeAccessIssue=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false
# pyright: reportUnknownParameterType=false, reportUnknownMemberType=false, reportOperatorIssue=false
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, ClassVar, Literal, Self
from uuid import UUID

from planner.kernel.generated._codec import record_from_json, record_to_json

__all__ = [
    "PackTrust",
    "PackView",
    "PackViewVersionsItem",
    "PacksView",
    "PacksViewItemsItem",
    "PacksViewItemsItemVersionsItem",
    "ResolutionView",
    "ResolutionViewCandidatesItem",
    "ResourceKind",
    "ResourceVersionView",
    "ResourceVersionViewFilesItem",
    "ResourcesView",
    "ResourcesViewItemsItem",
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
class PackViewVersionsItem:
    version_id: UUID
    version: str
    state: Literal["active", "retired"]
    installed_at: datetime
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:pack:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PackViewVersionsItem._FIELDS = (
    ("version_id", "version_id", ("uuid", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("state", "state", ("literal", (), ("active", "retired"), ()), True, None, False, ""),
    ("installed_at", "installed_at", ("datetime", (), (), ()), True, None, False, ""),
)
_SPEC_PackViewVersionsItem = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "PackViewVersionsItem"),
)
_JSON_MODE_PackViewVersionsItem = False


@dataclass(frozen=True, slots=True)
class PackView:
    pack_id: UUID
    slug: str
    title: str
    trust: PackTrust
    priority: int
    versions: tuple[PackViewVersionsItem, ...]
    manifest: Mapping[str, Any]
    resources_by_kind: Mapping[str, int]
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:pack:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PackView._FIELDS = (
    ("pack_id", "pack_id", ("uuid", (), (), ()), True, None, False, ""),
    ("slug", "slug", ("str", (), (), ()), True, None, False, ""),
    ("title", "title", ("str", (), (), ()), True, None, False, ""),
    (
        "trust",
        "trust",
        ("ref", (), (), ("planner.modules.extensions.generated.views", "PackTrust")),
        True,
        None,
        False,
        "",
    ),
    ("priority", "priority", ("int", (), (), ()), True, None, False, ""),
    (
        "versions",
        "versions",
        (
            "array",
            (("ref", (), (), ("planner.modules.extensions.generated.views", "PackViewVersionsItem")),),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
    ("manifest", "manifest", ("map", (("any", (), (), ()),), (), ()), True, None, False, ""),
    (
        "resources_by_kind",
        "resources_by_kind",
        ("map", (("int", (), (), ()),), (), ()),
        True,
        None,
        False,
        "",
    ),
)
_SPEC_PackView = ("record", (), (), ("planner.modules.extensions.generated.views", "PackView"))
_JSON_MODE_PackView = False


@dataclass(frozen=True, slots=True)
class PacksViewItemsItemVersionsItem:
    version_id: UUID
    version: str
    state: Literal["active", "retired"]
    installed_at: datetime
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:packs:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PacksViewItemsItemVersionsItem._FIELDS = (
    ("version_id", "version_id", ("uuid", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("state", "state", ("literal", (), ("active", "retired"), ()), True, None, False, ""),
    ("installed_at", "installed_at", ("datetime", (), (), ()), True, None, False, ""),
)
_SPEC_PacksViewItemsItemVersionsItem = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "PacksViewItemsItemVersionsItem"),
)
_JSON_MODE_PacksViewItemsItemVersionsItem = False


@dataclass(frozen=True, slots=True)
class PacksViewItemsItem:
    pack_id: UUID
    slug: str
    title: str
    trust: PackTrust
    priority: int
    versions: tuple[PacksViewItemsItemVersionsItem, ...]
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:packs:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PacksViewItemsItem._FIELDS = (
    ("pack_id", "pack_id", ("uuid", (), (), ()), True, None, False, ""),
    ("slug", "slug", ("str", (), (), ()), True, None, False, ""),
    ("title", "title", ("str", (), (), ()), True, None, False, ""),
    (
        "trust",
        "trust",
        ("ref", (), (), ("planner.modules.extensions.generated.views", "PackTrust")),
        True,
        None,
        False,
        "",
    ),
    ("priority", "priority", ("int", (), (), ()), True, None, False, ""),
    (
        "versions",
        "versions",
        (
            "array",
            (
                (
                    "ref",
                    (),
                    (),
                    ("planner.modules.extensions.generated.views", "PacksViewItemsItemVersionsItem"),
                ),
            ),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
)
_SPEC_PacksViewItemsItem = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "PacksViewItemsItem"),
)
_JSON_MODE_PacksViewItemsItem = False


@dataclass(frozen=True, slots=True)
class PacksView:
    items: tuple[PacksViewItemsItem, ...]
    next_cursor: str | None
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:packs:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


PacksView._FIELDS = (
    (
        "items",
        "items",
        (
            "array",
            (("ref", (), (), ("planner.modules.extensions.generated.views", "PacksViewItemsItem")),),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
    (
        "next_cursor",
        "next_cursor",
        ("union", (("str", (), (), ()), ("null", (), (), ())), (), ()),
        True,
        None,
        False,
        "",
    ),
)
_SPEC_PacksView = ("record", (), (), ("planner.modules.extensions.generated.views", "PacksView"))
_JSON_MODE_PacksView = False


@dataclass(frozen=True, slots=True)
class ResolutionViewCandidatesItem:
    pack: str
    version: str
    digest: str
    verdict: str
    reason: str
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:resolution:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResolutionViewCandidatesItem._FIELDS = (
    ("pack", "pack", ("str", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("digest", "digest", ("str", (), (), ()), True, None, False, ""),
    ("verdict", "verdict", ("str", (), (), ()), True, None, False, ""),
    ("reason", "reason", ("str", (), (), ()), True, None, False, ""),
)
_SPEC_ResolutionViewCandidatesItem = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "ResolutionViewCandidatesItem"),
)
_JSON_MODE_ResolutionViewCandidatesItem = False


@dataclass(frozen=True, slots=True)
class ResourceVersionViewFilesItem:
    path: str
    size_bytes: int
    digest: str
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:resource-version:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourceVersionViewFilesItem._FIELDS = (
    ("path", "path", ("str", (), (), ()), True, None, False, ""),
    ("size_bytes", "size_bytes", ("int", (), (), ()), True, None, False, ""),
    ("digest", "digest", ("str", (), (), ()), True, None, False, ""),
)
_SPEC_ResourceVersionViewFilesItem = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "ResourceVersionViewFilesItem"),
)
_JSON_MODE_ResourceVersionViewFilesItem = False


@dataclass(frozen=True, slots=True)
class ResourceVersionView:
    resource_version_id: UUID
    kind: ResourceKind
    key: str
    version: str
    digest: str
    pack_version_id: UUID
    manifest: Mapping[str, Any]
    files: tuple[ResourceVersionViewFilesItem, ...]
    bodies: Mapping[str, str] | None = None
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:resource-version:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourceVersionView._FIELDS = (
    ("resource_version_id", "resource_version_id", ("uuid", (), (), ()), True, None, False, ""),
    (
        "kind",
        "kind",
        ("ref", (), (), ("planner.modules.extensions.generated.views", "ResourceKind")),
        True,
        None,
        False,
        "",
    ),
    ("key", "key", ("str", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("digest", "digest", ("str", (), (), ()), True, None, False, ""),
    ("pack_version_id", "pack_version_id", ("uuid", (), (), ()), True, None, False, ""),
    ("manifest", "manifest", ("map", (("any", (), (), ()),), (), ()), True, None, False, ""),
    (
        "files",
        "files",
        (
            "array",
            (
                (
                    "ref",
                    (),
                    (),
                    ("planner.modules.extensions.generated.views", "ResourceVersionViewFilesItem"),
                ),
            ),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
    ("bodies", "bodies", ("map", (("str", (), (), ()),), (), ()), False, None, False, ""),
)
_SPEC_ResourceVersionView = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "ResourceVersionView"),
)
_JSON_MODE_ResourceVersionView = False


@dataclass(frozen=True, slots=True)
class ResolutionView:
    chosen: ResourceVersionView | None
    candidates: tuple[ResolutionViewCandidatesItem, ...]
    diagnostics: tuple[Mapping[str, Any], ...]
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:resolution:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResolutionView._FIELDS = (
    (
        "chosen",
        "chosen",
        (
            "union",
            (
                ("ref", (), (), ("planner.modules.extensions.generated.views", "ResourceVersionView")),
                ("null", (), (), ()),
            ),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
    (
        "candidates",
        "candidates",
        (
            "array",
            (
                (
                    "ref",
                    (),
                    (),
                    ("planner.modules.extensions.generated.views", "ResolutionViewCandidatesItem"),
                ),
            ),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
    (
        "diagnostics",
        "diagnostics",
        ("array", (("map", (("any", (), (), ()),), (), ()),), (), ()),
        True,
        None,
        False,
        "",
    ),
)
_SPEC_ResolutionView = ("record", (), (), ("planner.modules.extensions.generated.views", "ResolutionView"))
_JSON_MODE_ResolutionView = False


@dataclass(frozen=True, slots=True)
class ResourcesViewItemsItem:
    kind: ResourceKind
    key: str
    version: str
    digest: str
    pack_slug: str
    pack_version: str
    verdict: Literal["clean", "quarantine"]
    quarantined: bool
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:resources:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourcesViewItemsItem._FIELDS = (
    (
        "kind",
        "kind",
        ("ref", (), (), ("planner.modules.extensions.generated.views", "ResourceKind")),
        True,
        None,
        False,
        "",
    ),
    ("key", "key", ("str", (), (), ()), True, None, False, ""),
    ("version", "version", ("str", (), (), ()), True, None, False, ""),
    ("digest", "digest", ("str", (), (), ()), True, None, False, ""),
    ("pack_slug", "pack_slug", ("str", (), (), ()), True, None, False, ""),
    ("pack_version", "pack_version", ("str", (), (), ()), True, None, False, ""),
    ("verdict", "verdict", ("literal", (), ("clean", "quarantine"), ()), True, None, False, ""),
    ("quarantined", "quarantined", ("bool", (), (), ()), True, None, False, ""),
)
_SPEC_ResourcesViewItemsItem = (
    "record",
    (),
    (),
    ("planner.modules.extensions.generated.views", "ResourcesViewItemsItem"),
)
_JSON_MODE_ResourcesViewItemsItem = False


@dataclass(frozen=True, slots=True)
class ResourcesView:
    items: tuple[ResourcesViewItemsItem, ...]
    next_cursor: str | None
    SCHEMA_URN: ClassVar[str] = "urn:planner:extensions:view:resources:v1"
    _FIELDS: ClassVar[tuple]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        return record_from_json(cls, data)

    def to_json(self) -> dict[str, Any]:
        return record_to_json(self)


ResourcesView._FIELDS = (
    (
        "items",
        "items",
        (
            "array",
            (("ref", (), (), ("planner.modules.extensions.generated.views", "ResourcesViewItemsItem")),),
            (),
            (),
        ),
        True,
        None,
        False,
        "",
    ),
    (
        "next_cursor",
        "next_cursor",
        ("union", (("str", (), (), ()), ("null", (), (), ())), (), ()),
        True,
        None,
        False,
        "",
    ),
)
_SPEC_ResourcesView = ("record", (), (), ("planner.modules.extensions.generated.views", "ResourcesView"))
_JSON_MODE_ResourcesView = False
