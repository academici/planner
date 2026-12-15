"""Views of permission sets and task authority shared by policy queries."""

from __future__ import annotations

from typing import cast

from planner.kernel.json_types import JsonObject, JsonValue
from planner.modules.policy.domain.operations import TaskAuthority
from planner.modules.policy.domain.paths import PathRule
from planner.modules.policy.domain.permission_set import PermissionSet, canonical_document
from planner.modules.policy.domain.render import view_document
from planner.modules.policy.generated import documents, views
from planner.platform.jsonc.digest import digest

__all__ = ["authority_view", "permission_set_view", "rule_document"]


def rule_document(rule: PathRule) -> JsonObject:
    doc: JsonObject = {"scope": rule.scope.value, "pattern": rule.pattern}
    if rule.mount is not None:
        doc["mount"] = rule.mount
    return doc


def permission_set_view(perms: PermissionSet) -> views.PermissionSetView:
    """The view with the digest of the canonical form."""
    document = view_document(perms)
    document["digest"] = digest(canonical_document(perms))
    return views.PermissionSetView.from_json(document)


def authority_view(authority: TaskAuthority) -> documents.TaskAuthority:
    write_scope: JsonValue = (
        None if authority.write_scope is None else [rule_document(rule) for rule in authority.write_scope]
    )
    document: JsonObject = {
        "write_scope": write_scope,
        "delete_scope": cast("JsonValue", [rule_document(rule) for rule in authority.delete_scope]),
        "operations": cast("JsonValue", sorted(item.value for item in authority.operations)),
        "capabilities": cast("JsonValue", sorted(item.value for item in authority.capabilities)),
    }
    return documents.TaskAuthority.from_json(document)
