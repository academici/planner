"""Application service helpers for the planning AgentType registry and editor."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict
from planner.kernel.ids import PrincipalId, ScopeId
from planner.modules.planning.domain.agent_type import (
    AgentType,
    AgentTypeId,
    AgentTypeSpec,
    AgentTypeState,
    ExportedAgentProfile,
    archive_agent_type,
    create_agent_type,
    export_agent_profile,
    update_agent_type,
)
from planner.modules.planning.ports import AgentTypeRepository

if TYPE_CHECKING:
    from planner.kernel.id_generator import IdGenerator
    from planner.kernel.ports_uow import UnitOfWork

__all__ = [
    "archive_agent_type_entry",
    "create_agent_type_entry",
    "export_agent_type_profile",
    "get_agent_type_entry",
    "list_agent_types_for_scope",
    "update_agent_type_entry",
]


def create_agent_type_entry(
    uow: UnitOfWork,
    *,
    scope_id: ScopeId,
    key: str,
    spec: AgentTypeSpec,
    actor: PrincipalId,
    now: datetime,
    ids: IdGenerator,
) -> AgentType:
    """Register a new policy-bounded ``AgentType`` in ``scope_id``."""
    repo = uow.repo(AgentTypeRepository)
    if repo.find_by_key(scope_id, key) is not None:
        raise Conflict(
            ErrorCode.ALREADY_EXISTS,
            f"agent type {key!r} already exists in scope",
            details={"scope_id": str(scope_id), "key": key},
        )
    created = create_agent_type(
        AgentTypeId(ids.new_id()),
        scope_id,
        key,
        spec,
        actor=actor,
        now=now,
    )
    repo.add(created)
    return created


def update_agent_type_entry(
    uow: UnitOfWork,
    *,
    agent_type_id: AgentTypeId,
    spec: AgentTypeSpec,
    expected_version: int,
    actor: PrincipalId,
    now: datetime,
) -> AgentType:
    """Edit an existing ``AgentType`` using optimistic version CAS."""
    repo = uow.repo(AgentTypeRepository)
    current = repo.lock(agent_type_id)
    updated = update_agent_type(
        current,
        spec,
        expected_version=expected_version,
        actor=actor,
        now=now,
    )
    repo.save(updated, expected_version=expected_version)
    return updated


def archive_agent_type_entry(
    uow: UnitOfWork,
    *,
    agent_type_id: AgentTypeId,
    expected_version: int,
    actor: PrincipalId,
    now: datetime,
) -> AgentType:
    """Archive an ``AgentType``."""
    repo = uow.repo(AgentTypeRepository)
    current = repo.lock(agent_type_id)
    archived = archive_agent_type(
        current,
        expected_version=expected_version,
        actor=actor,
        now=now,
    )
    if archived is not current:
        repo.save(archived, expected_version=expected_version)
    return archived


def get_agent_type_entry(uow: UnitOfWork, agent_type_id: AgentTypeId) -> AgentType:
    return uow.repo(AgentTypeRepository).get(agent_type_id)


def list_agent_types_for_scope(
    uow: UnitOfWork, scope_id: ScopeId, *, state: AgentTypeState | None = None
) -> tuple[AgentType, ...]:
    return uow.repo(AgentTypeRepository).list_for_scope(scope_id, state=state)


def export_agent_type_profile(
    uow: UnitOfWork,
    agent_type_id: AgentTypeId,
    *,
    host_policy_ceiling: Mapping[str, object] | None = None,
) -> ExportedAgentProfile:
    """Load ``agent_type_id`` and export its immutable profile data for ``orch``."""
    agent_type = uow.repo(AgentTypeRepository).get(agent_type_id)
    return export_agent_profile(agent_type, host_policy_ceiling=host_policy_ceiling)
