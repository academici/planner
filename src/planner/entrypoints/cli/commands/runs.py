"""Run, review, autopilot, budget, context, and research CLI commands."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path
from typing import Any, cast

from planner.entrypoints.cli._context import CliContext
from planner.entrypoints.cli._http_client import HttpPlannerClient
from planner.entrypoints.cli._output import kv_lines, render, render_table
from planner.kernel.actor import SYSTEM_PRINCIPAL_ID
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, PreconditionFailed, ValidationFailed
from planner.kernel.ids import PrincipalId, ProjectId, RunId, ScopeId, WorkspaceId
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.modules.execution import public as execution
from planner.modules.planning import public as planning
from planner.modules.workspace import public as workspace

from . import CommandGroup, SubParsers

__all__ = ["GROUPS"]


def _require_embedded_app(ctx: CliContext, operation: str) -> Any:
    if ctx.app is None:
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            f"Operation {operation} requires an embedded control-plane session or server route",
            details={"operation": operation},
        )
    return ctx.app


def _run_list(args: argparse.Namespace, ctx: CliContext) -> int:
    project_id = ctx.resolve_project(args.project)
    if isinstance(ctx.client, HttpPlannerClient):
        _, data, _ = ctx.client.request_json("GET", f"/api/v1/projects/{project_id}/runs", retry=True)
        return render(ctx, cast("dict[str, Any]", data), command=args.command_name)
    app = _require_embedded_app(ctx, "execution.list_runs")
    meta = RequestMeta(ctx.request_id, Surface.CLI, None, app.clock.now())
    with app.uow_factory(meta, readonly=True) as uow:
        runs = uow.repo(execution.RunRepository).list_active_for_project(project_id)
    rows = [
        {
            "run_id": str(r.id),
            "kind": r.kind.value,
            "status": r.status.value,
            "plan_id": str(r.plan_id) if r.plan_id else None,
            "revision_id": str(r.revision_id) if r.revision_id else None,
        }
        for r in runs
    ]
    return render(
        ctx,
        {"items": rows},
        command=args.command_name,
        human=lambda d: render_table(
            ctx,
            ("run_id", "kind", "status", "plan_id"),
            [
                [str(r["run_id"]), str(r["kind"]), str(r["status"]), str(r["plan_id"] or "-")]
                for r in d["items"]
            ],
        ),
    )


def _run_show(args: argparse.Namespace, ctx: CliContext) -> int:
    run_id = ctx.resolve_run(args.run_id)
    if isinstance(ctx.client, HttpPlannerClient):
        path = f"/api/v1/runs/{run_id}"
        _, header, _ = ctx.client.request_json("GET", path, retry=True)
        _, details, _ = ctx.client.request_json("GET", path + "/tasks", retry=True)
        return render(
            ctx,
            {**cast("dict[str, Any]", header), **cast("dict[str, Any]", details)},
            command=args.command_name,
        )
    app = _require_embedded_app(ctx, "execution.get_run")
    meta = RequestMeta(ctx.request_id, Surface.CLI, None, app.clock.now())
    with app.uow_factory(meta, readonly=True) as uow:
        run = uow.repo(execution.RunRepository).get(run_id)
        tasks = uow.repo(execution.RunTaskRepository).list_for_run(run_id)
    payload = {
        "run_id": str(run.id),
        "kind": run.kind.value,
        "status": run.status.value,
        "project_id": str(run.project_id),
        "tasks": [{"task_id": str(t.id), "key": t.display_key, "status": t.status.value} for t in tasks],
    }
    return render(
        ctx,
        payload,
        command=args.command_name,
        human=lambda d: kv_lines(
            ctx, [("run_id", d["run_id"]), ("kind", d["kind"]), ("status", d["status"])]
        ),
        essential=lambda d: str(d["run_id"]),
    )


def _run_overrides(args: argparse.Namespace) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if args.calibration is not None:
        try:
            values = tomllib.loads(Path(args.calibration).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationFailed(ErrorCode.CONFIG_INVALID, f"Cannot read calibration file: {exc}") from exc
    for name in ("preset", "detail", "blockers", "review_rounds", "rework_rounds", "max_units"):
        if (value := getattr(args, name)) is not None:
            values[name] = value
    return values


def _run_start(args: argparse.Namespace, ctx: CliContext) -> int:
    client = ctx.client
    if not isinstance(client, HttpPlannerClient):
        raise CapabilityUnavailable(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "Planned runs require an HTTP profile for server readiness and scheduling",
        )
    plan_id = ctx.resolve_plan(args.plan)
    if args.revision is None:
        revision_id = cast(
            "planning.PlanView", client.ask(planning.GetPlan(plan_id=plan_id))
        ).current_revision_id
    else:
        revision_id = ctx.resolve_revision(plan_id, args.revision)
    if revision_id is None:
        raise PreconditionFailed(ErrorCode.INVALID_TRANSITION, "Plan has no published revision")
    inputs: dict[str, Any] = {"overrides": _run_overrides(args)}
    if args.phase or args.task:
        inputs["selection"] = {"phases": args.phase, "task_keys": args.task}
    path = f"/api/v1/plans/{plan_id}"
    _, raw, _ = client.request_json("POST", f"{path}/revisions/{revision_id}/readiness", body=inputs)
    report = cast("dict[str, Any]", raw)
    if report.get("status") not in {"ready", "ready_with_advisories", "not_ready"} or not report.get(
        "report_id"
    ):
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, "Malformed readiness report")
    if report["status"] == "not_ready":
        errors = [f["message"] for f in report.get("findings", ()) if f.get("severity") == "error"]
        message = "\n".join(["Plan is not ready", *errors[:5]])
        raise PreconditionFailed(ErrorCode.PLAN_NOT_READY, message, details=report)
    if args.dry_run:
        return render(ctx, report, command="execution.readiness")
    _, started, _ = client.request_json(
        "POST",
        f"{path}/runs",
        body={**inputs, "revision_id": str(revision_id), "readiness_report_id": report["report_id"]},
        idempotency_key=args.idempotency_key or ctx.new_idempotency_key(),
        retry=True,
    )
    return render(
        ctx, started, command=args.command_name, essential=lambda d: str(cast("dict[str, Any]", d)["run_id"])
    )


def _run_adhoc_cmd(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded_app(ctx, "execution.run_adhoc")
    proj_id = ctx.resolve_project(args.project)
    proj_view = cast("workspace.ProjectView", ctx.client.ask(workspace.GetProject(project_id=proj_id)))
    ws_id = WorkspaceId(proj_view.workspace_id)
    resolved_proj = ProjectId(proj_view.project_id)
    req = execution.AdhocRequestInput(
        request_id=ctx.request_id,
        task_key=args.task_key,
        title=args.title or args.prompt[:80],
        instruction_text=args.prompt,
        work_kind=args.work_kind,
    )
    meta = RequestMeta(ctx.request_id, Surface.CLI, ctx.new_idempotency_key(), app.clock.now())
    with app.uow_factory(meta, readonly=False) as uow:
        run, _, tasks = execution.run_adhoc(
            uow,
            workspace_id=ws_id,
            project_id=resolved_proj,
            scope_id=ScopeId(resolved_proj),
            request=req,
            created_by=PrincipalId(SYSTEM_PRINCIPAL_ID),
            ids=app.ids,
            now=app.clock.now(),
        )
        uow.commit()
    return render(
        ctx,
        {"run_id": str(run.id), "status": run.status.value, "tasks": len(tasks)},
        command=args.command_name,
        human=lambda d: kv_lines(ctx, [("run_id", d["run_id"]), ("status", d["status"])]),
        essential=lambda d: str(d["run_id"]),
    )


def _run_control(args: argparse.Namespace, ctx: CliContext) -> int:
    run_id = ctx.resolve_run(args.run_id)
    if isinstance(ctx.client, HttpPlannerClient):
        _, result, _ = ctx.client.request_json(
            "POST",
            f"/api/v1/runs/{run_id}/{args.verb}",
            body={},
            idempotency_key=args.idempotency_key or ctx.new_idempotency_key(),
            retry=True,
        )
        return render(ctx, cast("dict[str, Any]", result), command=args.command_name)
    app = _require_embedded_app(ctx, f"execution.{args.verb}_run")
    meta = RequestMeta(ctx.request_id, Surface.CLI, ctx.new_idempotency_key(), app.clock.now())
    with app.uow_factory(meta, readonly=False) as uow:
        if args.verb == "pause":
            run = execution.pause_run(uow, run_id=run_id, now=app.clock.now())
        elif args.verb == "resume":
            run = execution.resume_run(uow, run_id=run_id, now=app.clock.now())
        else:
            run = execution.cancel_run(uow, run_id=run_id, now=app.clock.now())
        uow.commit()
    return render(
        ctx,
        {"run_id": str(run.id), "status": run.status.value},
        command=args.command_name,
        human=lambda d: kv_lines(ctx, [("run_id", d["run_id"]), ("status", d["status"])]),
        essential=lambda d: str(d["run_id"]),
    )


def _run_events(args: argparse.Namespace, ctx: CliContext) -> int:
    ws_id = ctx.resolve_workspace(args.workspace)
    stream = ctx.client.events(workspace_id=ws_id, after=args.after, wait_seconds=args.wait)
    items = [event.to_json() for event in stream]
    return render(ctx, {"items": items}, command=args.command_name)


def _review_cmd(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded_app(ctx, "execution.request_review")
    proj_id = ctx.resolve_project(args.project)
    proj_view = cast("workspace.ProjectView", ctx.client.ask(workspace.GetProject(project_id=proj_id)))
    ws_id = WorkspaceId(proj_view.workspace_id)
    resolved_proj = ProjectId(proj_view.project_id)
    req = execution.ReviewRequestInput(
        request_id=ctx.request_id,
        title=args.title,
        target=execution.ReviewTarget(
            repository="repo",
            tree_digest="sha256:" + "0" * 64,
            working_tree=True,
        ),
        focus_instructions=args.prompt,
    )
    meta = RequestMeta(ctx.request_id, Surface.CLI, ctx.new_idempotency_key(), app.clock.now())
    with app.uow_factory(meta, readonly=False) as uow:
        run, _, record, _ = execution.request_review(
            uow,
            workspace_id=ws_id,
            project_id=resolved_proj,
            scope_id=ScopeId(resolved_proj),
            request=req,
            created_by=PrincipalId(SYSTEM_PRINCIPAL_ID),
            ids=app.ids,
            now=app.clock.now(),
        )
        uow.commit()
    return render(
        ctx,
        {"run_id": str(run.id), "review_request_id": str(record.id), "status": run.status.value},
        command=args.command_name,
        essential=lambda d: str(d["run_id"]),
    )


def _autopilot_tick(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded_app(ctx, "execution.autopilot_tick")
    proj_id = ctx.resolve_project(args.project)
    meta = RequestMeta(ctx.request_id, Surface.CLI, ctx.new_idempotency_key(), app.clock.now())
    with app.uow_factory(meta, readonly=False) as uow:
        scheduled = execution.autopilot_tick(uow, project_id=proj_id, limit=args.limit, now=app.clock.now())
        uow.commit()
    payload = {"scheduled": {str(k): [str(t) for t in v] for k, v in scheduled.items()}}
    return render(ctx, payload, command=args.command_name)


def _budget_status(args: argparse.Namespace, ctx: CliContext) -> int:
    app = _require_embedded_app(ctx, "execution.budget")
    scope = ctx.resolve_scope(args.scope)
    meta = RequestMeta(ctx.request_id, Surface.CLI, None, app.clock.now())
    with app.uow_factory(meta, readonly=True) as uow:
        account = uow.repo(execution.BudgetRepository).get_for_run(RunId(scope.id))
    payload = (
        {"scope_id": str(scope.id), "present": False}
        if account is None
        else {
            "scope_id": str(scope.id),
            "present": True,
            "max_tokens": account.max_tokens,
            "used_tokens": account.used_tokens,
            "reserved_tokens": account.reserved_tokens,
            "max_cost_microusd": account.max_cost_microusd,
            "used_cost_microusd": account.used_cost_microusd,
            "reserved_cost_microusd": account.reserved_cost_microusd,
        }
    )
    return render(ctx, payload, command=args.command_name)


def _register_run(sub: SubParsers) -> None:
    parser = sub.add_parser("run", help="manage planned and ad-hoc runs")
    verbs = parser.add_subparsers(dest="verb", required=True)

    p_list = verbs.add_parser("list", help="list active runs for a project")
    p_list.add_argument("--project", default=None)
    p_list.set_defaults(run=_run_list, command_name="execution.list_runs")

    p_show = verbs.add_parser("show", help="show run and tasks")
    p_show.add_argument("run_id")
    p_show.set_defaults(run=_run_show, command_name="execution.get_run")

    p_start = verbs.add_parser("start", help="start a run from a published plan revision")
    p_start.add_argument("plan")
    p_start.add_argument("--revision", default=None)
    p_start.add_argument("--idempotency-key", help="reuse for retries of the same planned run")
    p_start.add_argument("--dry-run", action="store_true", help="check readiness without starting a run")
    p_start.add_argument("--calibration", help="explicit TOML file of run overrides")
    p_start.add_argument("--preset", choices=("fast", "balanced", "strict"))
    p_start.add_argument("--detail", choices=("light", "balanced", "strict"))
    p_start.add_argument("--blockers", choices=("local", "owner"))
    p_start.add_argument("--review-rounds", type=int)
    p_start.add_argument("--rework-rounds", type=int)
    p_start.add_argument("--max-units", type=int)
    p_start.add_argument("--phase", action="append", default=[], help="select a phase and prerequisites")
    p_start.add_argument("--task", action="append", default=[], help="select a task and prerequisites")
    p_start.set_defaults(run=_run_start, command_name="execution.start_planned_run")

    p_adhoc = verbs.add_parser("adhoc", help="start an ad-hoc project run without a plan")
    p_adhoc.add_argument("prompt")
    p_adhoc.add_argument("--project", default=None)
    p_adhoc.add_argument("--task-key", default="adhoc-1")
    p_adhoc.add_argument("--title", default=None)
    p_adhoc.add_argument("--work-kind", default="code")
    p_adhoc.set_defaults(run=_run_adhoc_cmd, command_name="execution.run_adhoc")

    for verb in ("pause", "resume", "cancel"):
        p_ctl = verbs.add_parser(verb, help=f"{verb} a run")
        p_ctl.add_argument("run_id")
        p_ctl.add_argument("--idempotency-key", help="reuse for retries of the same HTTP operation")
        p_ctl.set_defaults(run=_run_control, command_name=f"execution.{verb}_run")

    p_ev = verbs.add_parser("events", help="read workspace durable events")
    p_ev.add_argument("--workspace", default=None)
    p_ev.add_argument("--after", type=int, default=0)
    p_ev.add_argument("--wait", type=float, default=0.0)
    p_ev.set_defaults(run=_run_events, command_name="events.stream")


def _register_review(sub: SubParsers) -> None:
    parser = sub.add_parser("review", help="request a standalone project review")
    parser.add_argument("prompt")
    parser.add_argument("--project", default=None)
    parser.add_argument("--title", default="Code review")
    parser.set_defaults(run=_review_cmd, command_name="execution.request_review")


def _register_autopilot(sub: SubParsers) -> None:
    parser = sub.add_parser("autopilot", help="trigger or inspect campaign autopilot")
    verbs = parser.add_subparsers(dest="ap_verb", required=True)
    p_tick = verbs.add_parser("tick", help="run one autopilot scheduling tick")
    p_tick.add_argument("--project", default=None)
    p_tick.add_argument("--limit", type=int, default=10)
    p_tick.set_defaults(run=_autopilot_tick, command_name="execution.autopilot_tick")


def _register_budget(sub: SubParsers) -> None:
    parser = sub.add_parser("budget", help="inspect execution budgets")
    verbs = parser.add_subparsers(dest="budget_verb", required=True)
    p_show = verbs.add_parser("show", help="show budget account for a scope")
    p_show.add_argument("--scope", default=None)
    p_show.set_defaults(run=_budget_status, command_name="execution.budget")


GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup("run", "manage planned and ad-hoc runs", _register_run, requires_backend=True, order=30),
    CommandGroup("review", "request standalone reviews", _register_review, requires_backend=True, order=31),
    CommandGroup(
        "autopilot", "control campaign autopilot", _register_autopilot, requires_backend=True, order=32
    ),
    CommandGroup("budget", "inspect execution budgets", _register_budget, requires_backend=True, order=33),
)
