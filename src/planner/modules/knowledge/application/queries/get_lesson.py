"""Get one lesson only from its named workspace."""

from typing import Any, cast
from uuid import UUID

from planner.application_bus.context import QueryContext
from planner.application_bus.registry import QuerySpec
from planner.kernel.ids import WorkspaceId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.knowledge.application.lesson_operations import require_lesson
from planner.modules.knowledge.application.scopes import workspace_ref
from planner.modules.knowledge.application.views import lesson_view
from planner.modules.knowledge.domain.lesson import LessonId
from planner.modules.knowledge.generated.queries import GetLesson
from planner.modules.knowledge.generated.views import (
    LessonView,
    LessonViewDefsLessonView,
    lesson_view_from_json,
)


def handle(query: dict[str, Any], _ctx: QueryContext, uow: UnitOfWork) -> LessonView:
    row = require_lesson(uow, LessonId(UUID(query["lesson_id"])), WorkspaceId(UUID(query["workspace_id"])))
    return lesson_view_from_json(lesson_view(row))


SPEC = QuerySpec(
    name="knowledge.get_lesson",
    dto=cast("type[dict[str, Any]]", GetLesson),
    result=LessonViewDefsLessonView,
    permission="lesson.read",
    scope_of=lambda query: workspace_ref(query["workspace_id"]),
    handler=handle,
)
