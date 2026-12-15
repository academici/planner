"""Build a read-only simulation from the pinned plan source and current model catalog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from planner.application_bus.registry import QuerySpec
from planner.kernel.ids import ScopeId
from planner.kernel.scopes import ScopeKind, ScopeRef
from planner.modules.planning.application.source_reader import read_source
from planner.modules.planning.domain.compile_graph import compile_execution_graph
from planner.modules.planning.domain.simulation import ModelMetrics, estimate_simulation
from planner.modules.planning.generated.queries import Simulate
from planner.modules.planning.generated.views import SimulationView

if TYPE_CHECKING:
    from planner.application_bus.context import QueryContext
    from planner.kernel.ports_uow import UnitOfWork

__all__ = ["SPEC"]


def scope_of(query: Simulate) -> ScopeRef:
    return ScopeRef(ScopeKind.PLAN, ScopeId(query.plan_id))


def handle(query: Simulate, ctx: QueryContext, uow: UnitOfWork) -> SimulationView:
    del ctx
    source = read_source(
        uow,
        plan_id=query.plan_id,
        revision_id=query.revision_id,
        draft_id=query.draft_id,
        expected_edit_version=query.expected_edit_version,
    )
    graph = compile_execution_graph(source.spec)
    metrics: dict[tuple[str, str], ModelMetrics] = {}
    result = estimate_simulation(graph, metrics, query.tokens_per_second)
    return SimulationView.from_json(
        {
            "basis": "heuristic",
            "source": source.source_view_json(),
            "task_count": result.task_count,
            "tokens": None if result.tokens is None else result.tokens._asdict(),
            "cost_usd_micros": None if result.cost_usd_micros is None else result.cost_usd_micros._asdict(),
            "duration_seconds": None
            if result.duration_seconds is None
            else result.duration_seconds._asdict(),
            "tokens_per_second": query.tokens_per_second,
        }
    )


SPEC = QuerySpec(
    name="planning.simulate",
    dto=Simulate,
    result=SimulationView,
    permission="plan.read",
    scope_of=scope_of,
    handler=handle,
)
