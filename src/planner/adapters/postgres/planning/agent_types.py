"""PostgreSQL ``AgentTypeRepository`` adapter."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Final, cast
from uuid import UUID

import psycopg

from planner.adapters.postgres.core.jsonb import require_aware, to_jsonb
from planner.adapters.postgres.planning.mapping import (
    already_exists,
    damaged,
    not_found,
    run,
)
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import Conflict
from planner.kernel.ids import PrincipalId, ScopeId
from planner.kernel.json_types import JsonValue
from planner.modules.planning.domain.agent_type import (
    AgentType,
    AgentTypeId,
    AgentTypeState,
    thaw_value,
)

__all__ = ["PostgresAgentTypeRepository"]

_SELECT: Final = """
SELECT id, scope_id, key, version, state, role, title, description, result_schema,
       model_class, effort, required_capabilities, optional_capabilities,
       isolation_profile, policy_profile, permission_layer, prompt, context, limits, llm,
       created_by, created_at, updated_by, updated_at
  FROM planner_planning.agent_types
"""

_GET: Final = _SELECT + " WHERE id = %s"
_LOCK: Final = _SELECT + " WHERE id = %s FOR UPDATE"
_FIND_BY_KEY: Final = _SELECT + " WHERE scope_id = %s AND key = %s"
_LIST_FOR_SCOPE: Final = (
    _SELECT + " WHERE scope_id = %s AND (%s::text IS NULL OR state = %s) ORDER BY key ASC, id ASC"
)

_INSERT: Final = """
INSERT INTO planner_planning.agent_types (
    id, scope_id, key, version, state, role, title, description, result_schema,
    model_class, effort, required_capabilities, optional_capabilities,
    isolation_profile, policy_profile, permission_layer, prompt, context, limits, llm,
    created_by, created_at, updated_by, updated_at
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s,
    %s, %s, %s, %s,
    %s, %s, %s, %s, %s, %s, %s,
    %s, %s, %s, %s
)
ON CONFLICT DO NOTHING
RETURNING id
"""

_SAVE: Final = """
UPDATE planner_planning.agent_types
   SET version = %s,
       state = %s,
       role = %s,
       title = %s,
       description = %s,
       result_schema = %s,
       model_class = %s,
       effort = %s,
       required_capabilities = %s,
       optional_capabilities = %s,
       isolation_profile = %s,
       policy_profile = %s,
       permission_layer = %s,
       prompt = %s,
       context = %s,
       limits = %s,
       llm = %s,
       updated_by = %s,
       updated_at = %s
 WHERE id = %s AND version = %s
 RETURNING id
"""


def _agent_type_from_row(row: tuple[object, ...]) -> AgentType:
    try:
        prompt_raw = cast("Mapping[str, list[object]]", row[16])
        prompt = {str(k): tuple(str(v) for v in vs) for k, vs in prompt_raw.items()}
        limits_raw = cast("Mapping[str, object]", row[18])
        limits = {str(k): int(cast("int", v)) for k, v in limits_raw.items()}
        return AgentType(
            id=AgentTypeId(cast("UUID", row[0])),
            scope_id=ScopeId(cast("UUID", row[1])),
            key=cast("str", row[2]),
            version=cast("int", row[3]),
            state=AgentTypeState(cast("str", row[4])),
            role=cast("str", row[5]),
            title=cast("str", row[6]),
            description=cast("str", row[7]),
            result_schema=cast("str", row[8]),
            model_class=cast("str", row[9]),
            effort=cast("str", row[10]),
            required_capabilities=tuple(cast("list[str]", row[11])),
            optional_capabilities=tuple(cast("list[str]", row[12])),
            isolation_profile=cast("str", row[13]),
            policy_profile=cast("str", row[14]),
            permission_layer=cast("Mapping[str, JsonValue]", row[15]),
            prompt=prompt,
            context=cast("Mapping[str, JsonValue]", row[17]),
            limits=limits,
            llm=cast("bool", row[19]),
            created_by=PrincipalId(cast("UUID", row[20])),
            created_at=cast("datetime", row[21]),
            updated_by=PrincipalId(cast("UUID", row[22])),
            updated_at=cast("datetime", row[23]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise damaged("agent_types", row[0], exc) from exc


class PostgresAgentTypeRepository:
    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def get(self, agent_type_id: AgentTypeId) -> AgentType:
        row = run(lambda: self._conn.execute(_GET, (agent_type_id,)).fetchone())
        if row is None:
            raise not_found("agent_type", agent_type_id)
        return _agent_type_from_row(row)

    def lock(self, agent_type_id: AgentTypeId) -> AgentType:
        row = run(lambda: self._conn.execute(_LOCK, (agent_type_id,)).fetchone())
        if row is None:
            raise not_found("agent_type", agent_type_id)
        return _agent_type_from_row(row)

    def find_by_key(self, scope_id: ScopeId, key: str) -> AgentType | None:
        row = run(lambda: self._conn.execute(_FIND_BY_KEY, (scope_id, key)).fetchone())
        return None if row is None else _agent_type_from_row(row)

    def add(self, agent_type: AgentType) -> None:
        params = (
            agent_type.id,
            agent_type.scope_id,
            agent_type.key,
            agent_type.version,
            agent_type.state.value,
            agent_type.role,
            agent_type.title,
            agent_type.description,
            agent_type.result_schema,
            agent_type.model_class,
            agent_type.effort,
            to_jsonb(list(agent_type.required_capabilities)),
            to_jsonb(list(agent_type.optional_capabilities)),
            agent_type.isolation_profile,
            agent_type.policy_profile,
            to_jsonb(thaw_value(agent_type.permission_layer)),
            to_jsonb(thaw_value(agent_type.prompt)),
            to_jsonb(thaw_value(agent_type.context)),
            to_jsonb(thaw_value(agent_type.limits)),
            agent_type.llm,
            agent_type.created_by,
            require_aware(agent_type.created_at),
            agent_type.updated_by,
            require_aware(agent_type.updated_at),
        )
        inserted = run(lambda: self._conn.execute(_INSERT, params).fetchone())
        if inserted is None:
            raise already_exists("agent_type", ref=str(agent_type.id), key=agent_type.key)

    def save(self, agent_type: AgentType, *, expected_version: int) -> None:
        params = (
            agent_type.version,
            agent_type.state.value,
            agent_type.role,
            agent_type.title,
            agent_type.description,
            agent_type.result_schema,
            agent_type.model_class,
            agent_type.effort,
            to_jsonb(list(agent_type.required_capabilities)),
            to_jsonb(list(agent_type.optional_capabilities)),
            agent_type.isolation_profile,
            agent_type.policy_profile,
            to_jsonb(thaw_value(agent_type.permission_layer)),
            to_jsonb(thaw_value(agent_type.prompt)),
            to_jsonb(thaw_value(agent_type.context)),
            to_jsonb(thaw_value(agent_type.limits)),
            agent_type.llm,
            agent_type.updated_by,
            require_aware(agent_type.updated_at),
            agent_type.id,
            expected_version,
        )
        updated = run(lambda: self._conn.execute(_SAVE, params).fetchone())
        if updated is None:
            current = self.lock(agent_type.id)
            raise Conflict(
                ErrorCode.VERSION_CONFLICT,
                f"agent type version mismatch: expected {expected_version}, found {current.version}",
                details={
                    "agent_type_id": str(agent_type.id),
                    "expected_version": expected_version,
                    "actual_version": current.version,
                },
            )

    def list_for_scope(
        self, scope_id: ScopeId, *, state: AgentTypeState | None = None
    ) -> tuple[AgentType, ...]:
        state_val = None if state is None else state.value
        rows = run(lambda: self._conn.execute(_LIST_FOR_SCOPE, (scope_id, state_val, state_val)).fetchall())
        return tuple(_agent_type_from_row(row) for row in rows)
