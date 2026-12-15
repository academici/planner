"""Deterministic OpenAPI 3.1.0 builder and HTTP endpoint for planner."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from importlib.resources import files
from typing import Any

from planner import __version__
from planner.bootstrap.modules import MANIFESTS
from planner.bootstrap.schema_loader import build_schema_registry
from planner.kernel.json_types import JsonObject
from planner.platform.schema.registry import SchemaRegistry

from ._asgi import Request, Response
from .routes.core import CORE_ROUTES
from .routing import Route

__all__ = [
    "build_openapi_document",
    "endpoint",
    "render_openapi_json",
]

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _problem_schema() -> JsonObject:
    return {
        "type": "object",
        "required": [
            "type",
            "title",
            "status",
            "code",
            "category",
            "detail",
            "details",
            "retryable",
            "request_id",
            "instance",
        ],
        "properties": {
            "type": {"type": "string"},
            "title": {"type": "string"},
            "status": {"type": "integer"},
            "code": {"type": "string"},
            "category": {"type": "string"},
            "detail": {"type": "string"},
            "details": {"type": "object"},
            "retryable": {"type": "boolean"},
            "request_id": {"type": "string"},
            "instance": {"type": "string"},
        },
    }


def _problem_response(description: str) -> JsonObject:
    return {
        "description": description,
        "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }


def _route_operation(route: Route, schemas: SchemaRegistry) -> JsonObject:
    params: list[Any] = [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in _PATH_PARAM_RE.findall(route.path)
    ]
    params.extend(
        {"name": name, "in": "query", "required": False, "schema": {"type": "string"}}
        for name in sorted(route.query_params)
    )
    if route.if_match_to is not None:
        params.append(
            {
                "name": "If-Match",
                "in": "header",
                "required": route.requires_if_match(schemas),
                "schema": {"type": "string", "pattern": r'^W/"v[1-9][0-9]*"$'},
            }
        )
    op: JsonObject = {
        "operationId": route.effective_operation_id,
        "tags": list(route.tags),
        "responses": {
            str(route.success_status): {
                "description": "Success",
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
            "401": _problem_response("Unauthenticated"),
            "403": _problem_response("Forbidden"),
            "409": _problem_response("Conflict"),
            "422": _problem_response("Validation failed"),
        },
    }
    if route.etag_from is not None:
        ok_resp = op["responses"]
        assert isinstance(ok_resp, dict)  # noqa: S101
        success = ok_resp[str(route.success_status)]
        assert isinstance(success, dict)  # noqa: S101
        success["headers"] = {"ETag": {"description": "Weak entity tag", "schema": {"type": "string"}}}
    if params:
        op["parameters"] = params
    if route.body != "none":
        media = "application/merge-patch+json" if route.body == "merge_patch" else "application/json"
        op["requestBody"] = {
            "required": True,
            "content": {media: {"schema": {"type": "object"}}},
        }
    return op


def _static_paths() -> dict[str, dict[str, Any]]:
    json_ok = {
        "200": {"description": "OK", "content": {"application/json": {"schema": {"type": "object"}}}},
        "401": _problem_response("Unauthenticated"),
        "403": _problem_response("Forbidden"),
        "409": _problem_response("Conflict"),
    }
    sse_ok = {
        "200": {
            "description": "Event stream",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        "401": _problem_response("Unauthenticated"),
        "403": _problem_response("Forbidden"),
        "429": _problem_response("Too many streams"),
    }
    return {
        "/health/live": {
            "get": {
                "operationId": "health_live",
                "tags": ["health"],
                "security": [],
                "responses": {
                    "200": {
                        "description": "Live",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
        "/health/ready": {
            "get": {
                "operationId": "health_ready",
                "tags": ["health"],
                "security": [],
                "responses": {
                    "200": {
                        "description": "Ready",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "503": {
                        "description": "Not ready",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                },
            }
        },
        "/api/v1/openapi.json": {
            "get": {
                "operationId": "get_openapi",
                "tags": ["meta"],
                "security": [],
                "responses": {
                    "200": {
                        "description": "OpenAPI 3.1.0 specification",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
        "/api/v1/events": {
            "get": {
                "operationId": "stream_workspace_events",
                "tags": ["events"],
                "parameters": [
                    {"name": "workspace_id", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "after", "in": "query", "required": False, "schema": {"type": "integer"}},
                    {
                        "name": "Last-Event-ID",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "responses": sse_ok,
            }
        },
        "/api/v1/projects/{project_id}/events/stream": {
            "get": {
                "operationId": "stream_project_events",
                "tags": ["events"],
                "parameters": [
                    {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "after", "in": "query", "required": False, "schema": {"type": "integer"}},
                    {"name": "snapshot", "in": "query", "required": False, "schema": {"type": "boolean"}},
                    {
                        "name": "Last-Event-ID",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "responses": sse_ok,
            }
        },
        "/api/v1/worker/heartbeat": {
            "post": {
                "operationId": "worker_heartbeat",
                "tags": ["worker"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/worker/assignments/claim": {
            "post": {
                "operationId": "worker_claim_assignment",
                "tags": ["worker"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/worker/assignments/{assignment_id}/heartbeat": {
            "post": {
                "operationId": "worker_assignment_heartbeat",
                "tags": ["worker"],
                "parameters": [
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/worker/assignments/{assignment_id}/stages": {
            "post": {
                "operationId": "worker_begin_stage",
                "tags": ["worker"],
                "parameters": [
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": {
                    "201": {
                        "description": "Created",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "401": _problem_response("Unauthenticated"),
                    "403": _problem_response("Forbidden"),
                    "409": _problem_response("Conflict"),
                },
            }
        },
        "/api/v1/worker/assignments/{assignment_id}/stages/{stage_record_id}/result": {
            "post": {
                "operationId": "worker_record_stage_result",
                "tags": ["worker"],
                "parameters": [
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "stage_record_id", "in": "path", "required": True, "schema": {"type": "string"}},
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/worker/assignments/{assignment_id}/release": {
            "post": {
                "operationId": "worker_release_assignment",
                "tags": ["worker"],
                "parameters": [
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/context-manifests/{manifest_id}/finalize": {
            "post": {
                "operationId": "worker_finalize_context_manifest",
                "tags": ["worker", "context"],
                "parameters": [
                    {"name": "manifest_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/worker/stages/{stage_record_id}/access": {
            "get": {
                "operationId": "worker_verify_stage_access",
                "tags": ["worker", "mcp"],
                "parameters": [
                    {"name": "stage_record_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "assignment_id", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "fencing_token", "in": "query", "required": True, "schema": {"type": "integer"}},
                ],
                "responses": json_ok,
            }
        },
        "/api/v1/worker/assignments/{assignment_id}/mcp": {
            "post": {
                "operationId": "worker_assignment_stage_mcp",
                "tags": ["worker", "mcp"],
                "parameters": [
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {
                        "name": "X-Planner-Fencing-Token",
                        "in": "header",
                        "required": True,
                        "schema": {"type": "integer", "minimum": 1},
                    },
                    {
                        "name": "X-Planner-Stage-Record-Id",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "format": "uuid"},
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": {
                    "200": {
                        "description": "JSON-RPC 2.0 response",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "204": {"description": "Notification accepted"},
                    "401": _problem_response("Unauthenticated"),
                    "403": _problem_response("Forbidden"),
                    "409": _problem_response("Lease lost or run inactive"),
                },
            }
        },
        "/api/v1/projects/{project_id}/hooks/plan-guard": {
            "post": {
                "operationId": "project_hook_plan_guard",
                "tags": ["project_hooks"],
                "parameters": [
                    {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/runs/{run_id}/hooks/review-gate": {
            "post": {
                "operationId": "project_hook_review_gate",
                "tags": ["project_hooks"],
                "parameters": [
                    {"name": "run_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": json_ok,
            }
        },
        "/api/v1/projects/{project_id}/hooks/session-context": {
            "get": {
                "operationId": "project_hook_session_context",
                "tags": ["project_hooks"],
                "parameters": [
                    {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "responses": json_ok,
            }
        },
        "/api/v1/runs/{run_id}/hooks/run-report": {
            "get": {
                "operationId": "project_hook_run_report",
                "tags": ["project_hooks"],
                "parameters": [
                    {"name": "run_id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "responses": json_ok,
            }
        },
    }


def build_openapi_document(
    *,
    routes: Sequence[Route] = CORE_ROUTES,
    schemas: SchemaRegistry | None = None,
) -> JsonObject:
    """Build the canonical OpenAPI 3.1.0 specification for planner HTTP API."""
    resolved_schemas = schemas or build_schema_registry(MANIFESTS)
    paths: dict[str, dict[str, Any]] = _static_paths()
    for route in routes:
        item = paths.setdefault(route.path, {})
        item[route.method.lower()] = _route_operation(route, resolved_schemas)
    ordered_paths: dict[str, Any] = {path: paths[path] for path in sorted(paths)}
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Planner Control Plane API",
            "version": __version__,
            "description": (
                "Provider-neutral project planning, revisions, execution control plane, SSE, and Stage MCP."
            ),
        },
        "security": [{"BearerAuth": []}],
        "paths": ordered_paths,
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            },
            "schemas": {
                "Problem": _problem_schema(),
            },
        },
    }


def render_openapi_json(
    *,
    routes: Sequence[Route] = CORE_ROUTES,
    schemas: SchemaRegistry | None = None,
) -> str:
    doc = build_openapi_document(routes=routes, schemas=schemas)
    return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


async def endpoint(_request: Request) -> Response:
    """Serve packaged ``openapi.json`` if present, else render deterministically."""
    resource = files("planner.entrypoints.api").joinpath("openapi.json")
    body = resource.read_bytes() if resource.is_file() else render_openapi_json().encode("utf-8")
    return Response(body, status_code=200, media_type="application/json")
