"""HTTP routes supporting the planner web frontend and Playwright E2E suite."""

from __future__ import annotations

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import AsgiRoute
from planner.entrypoints.api.middleware import BodyPolicy

from .auth_access import build_auth_access_routes
from .inbox_verdicts import build_inbox_verdict_routes
from .plans import build_plan_routes
from .runs import build_run_routes
from .settings_extensions import build_settings_extension_routes
from .workspace_files import build_workspace_file_routes

__all__ = ["WEB_BODY_POLICIES", "build_web_routes"]

WEB_BODY_POLICIES: tuple[BodyPolicy, ...] = (
    BodyPolicy("POST", "/api/v1/memberships", allow_empty_body=False),
    BodyPolicy("DELETE", "/api/v1/memberships/{scope_id}/{principal_id}", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/principals/{principal_id}/disable", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/tokens/{token_id}/rotate", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/workspaces/{workspace_id}/projects", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/workspaces/{workspace_id}/workers", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/workers/{worker_id}/state", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/config/import", allow_empty_body=False),
    BodyPolicy("PUT", "/api/v1/config/entries/{scope}/{key}", allow_empty_body=False),
    BodyPolicy("DELETE", "/api/v1/config/entries/{scope}/{key}", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/config/entries/{scope}/{key}/unset", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/config/entries/{scope}/{key}/lock", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/config/entries/{scope}/{key}/unlock", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/projects/{project_id}/files", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/workspaces/{workspace_id}/files", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/files/{file_id}/versions", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/files/{file_id}/trash", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/files/{file_id}/restore", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/projects/{project_id}/plans", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/changes", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/validate", allow_empty_body=True),
    BodyPolicy(
        "POST",
        "/api/v1/plans/{plan_id}/drafts/{draft_id}/publication-preview",
        allow_empty_body=True,
    ),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/publish", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/abandon", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/drafts/{draft_id}/rebase", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/restore", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/revisions/{revision_id}/readiness", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/plans/{plan_id}/runs", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/pause", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/resume", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/runs/{run_id}/cancel", allow_empty_body=True),
    BodyPolicy("POST", "/api/v1/decision-requests/{request_id}/answer", allow_empty_body=False),
    BodyPolicy("POST", "/api/v1/check-executions/{check_execution_id}/verdict", allow_empty_body=False),
)


def build_web_routes(app: App) -> tuple[AsgiRoute, ...]:
    """Construct web UI & Playwright API routes backed by the real control plane."""
    return (
        *build_auth_access_routes(app),
        *build_workspace_file_routes(app),
        *build_settings_extension_routes(app),
        *build_plan_routes(app),
        *build_run_routes(app),
        *build_inbox_verdict_routes(app),
    )
