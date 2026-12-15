"""Deterministic OpenAPI 3.1.0 builder and HTTP endpoint for planner."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping, Sequence
from importlib.resources import files
from typing import Any, cast

from planner import __version__
from planner.application_bus.registry import AnyCommandSpec, IdempotencyMode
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


def _planner_hook_schemas() -> dict[str, Any]:
    hook_mode: dict[str, Any] = {"type": "string", "enum": ["off", "warn", "strict"]}
    hook_decision: dict[str, Any] = {
        "type": "object",
        "required": [
            "schema_version",
            "surface",
            "mode",
            "verdict",
            "reason_code",
            "user_message",
            "agent_message",
            "additional_context",
        ],
        "properties": {
            "schema_version": {"type": "string", "const": "v1"},
            "surface": {"type": "string"},
            "mode": hook_mode,
            "verdict": {"type": "string", "enum": ["none", "allow", "warn", "ask", "deny", "context"]},
            "reason_code": {"type": ["string", "null"]},
            "user_message": {"type": ["string", "null"]},
            "agent_message": {"type": ["string", "null"]},
            "additional_context": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
    }
    return {
        "HookDecision": hook_decision,
        "PlannerHookRequest": {
            "type": "object",
            "required": ["schema_version", "project_id", "target", "surface", "event"],
            "properties": {
                "schema_version": {"type": "string", "const": "v1"},
                "project_id": {"type": "string", "format": "uuid"},
                "target": {
                    "type": "string",
                    "enum": ["claude_code", "codex", "cursor", "gemini_cli", "grok"],
                },
                "surface": {"type": "string"},
                "event": {"type": "object"},
                "mode": hook_mode,
            },
        },
        "PlannerHookResponse": {
            "type": "object",
            "properties": {
                "decision": {"anyOf": [{"$ref": "#/components/schemas/HookDecision"}, {"type": "null"}]},
                "policy_context": {"type": ["object", "null"]},
                "mode": {"anyOf": [hook_mode, {"type": "null"}]},
            },
            "additionalProperties": False,
        },
    }


def _worker_protocol_schemas() -> dict[str, Any]:
    worker_claim: dict[str, Any] = {
        "type": "object",
        "required": ["assignment_id", "attempt_id", "worker_id", "fencing_token"],
        "properties": {
            "assignment_id": {"type": "string", "format": "uuid"},
            "attempt_id": {"type": "string", "format": "uuid"},
            "worker_id": {"type": "string", "format": "uuid"},
            "fencing_token": {"type": "integer", "minimum": 1},
        },
    }
    stage_instruction: dict[str, Any] = {
        "type": "object",
        "required": ["kind"],
        "properties": {
            "kind": {"type": "string", "enum": ["run_stage", "release", "wait"]},
            "stage_id": {"type": ["string", "null"]},
            "stage_type": {"type": ["string", "null"]},
            "mode": {"type": ["string", "null"]},
            "round_no": {"type": ["integer", "null"]},
            "params": {"type": ["object", "null"]},
            "input_digest": {"type": ["string", "null"]},
            "not_before": {"type": ["string", "null"]},
            "release_reason": {"type": ["string", "null"]},
        },
    }
    return {
        "WorkerClaim": worker_claim,
        "StageInstruction": stage_instruction,
        "ClaimAssignmentRequest": {
            "type": "object",
            "required": ["worker_id", "host_id"],
            "properties": {
                "worker_id": {"type": "string", "format": "uuid"},
                "host_id": {"type": "string", "format": "uuid"},
                "workspace_id": {"type": "string", "format": "uuid"},
                "run_id": {"type": "string", "format": "uuid"},
                "task_id": {"type": "string", "format": "uuid"},
                "offer": {"type": "object"},
                "lease_ttl_seconds": {"type": "integer", "minimum": 1},
            },
        },
        "ClaimAssignmentResponse": {
            "anyOf": [
                {
                    "type": "object",
                    "required": [
                        "assignment_id",
                        "attempt_id",
                        "task_id",
                        "run_id",
                        "fencing_token",
                        "lease_expires_at",
                        "lease_ttl_seconds",
                        "renew_every_seconds",
                        "instruction",
                        "task",
                    ],
                    "properties": {
                        "assignment_id": {"type": "string", "format": "uuid"},
                        "attempt_id": {"type": "string", "format": "uuid"},
                        "task_id": {"type": "string", "format": "uuid"},
                        "run_id": {"type": "string", "format": "uuid"},
                        "fencing_token": {"type": "integer", "minimum": 1},
                        "lease_expires_at": {"type": "string", "format": "date-time"},
                        "lease_ttl_seconds": {"type": "integer", "minimum": 1},
                        "renew_every_seconds": {"type": "integer", "minimum": 1},
                        "instruction": {"$ref": "#/components/schemas/StageInstruction"},
                        "task": {"type": "object"},
                        "reaped": {"type": "array", "items": {"type": "object"}},
                    },
                },
                {
                    "type": "object",
                    "required": ["outcome"],
                    "properties": {"outcome": {"type": "string", "const": "nothing_to_claim"}},
                },
            ]
        },
        "StagedBlobRef": {
            "type": "object",
            "required": ["staged_blob_id", "workspace_id", "digest", "size", "media_type"],
            "properties": {
                "staged_blob_id": {"type": "string", "format": "uuid"},
                "workspace_id": {"type": "string", "format": "uuid"},
                "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "size": {"type": "integer", "minimum": 0},
                "media_type": {"type": "string"},
            },
        },
    }


def _problem_response(description: str) -> JsonObject:
    return {
        "description": description,
        "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }


def _sanitize_openapi_schema(node: Any) -> Any:
    if isinstance(node, Mapping):
        out: dict[str, Any] = {}
        for key, value in cast("Mapping[str, Any]", node).items():
            if key in {"$schema", "$id"}:
                continue
            out[key] = _sanitize_openapi_schema(value)
        return out
    if isinstance(node, list):
        return [_sanitize_openapi_schema(item) for item in cast("list[Any]", node)]
    return node


def _extract_field_schema(dto_schema: Mapping[str, Any], field_path: str) -> tuple[dict[str, Any], bool]:
    node: Mapping[str, Any] = dto_schema
    is_required = True
    for part in field_path.split("."):
        req_set = set(cast("Sequence[str]", node.get("required", ())))
        if part not in req_set:
            is_required = False
        props = cast("Mapping[str, Any]", node.get("properties", {}))
        child = props.get(part)
        if not isinstance(child, Mapping):
            return {"type": "string"}, is_required
        node = cast("Mapping[str, Any]", child)
    sanitized = cast("dict[str, Any]", _sanitize_openapi_schema(copy.deepcopy(node)))
    # Wire query/path scope parameters are serialized as "kind:uuid" or "instance" strings.
    nested_props = set(cast("Mapping[str, Any]", sanitized.get("properties", {})).keys())
    if {"kind", "id"} <= nested_props or {"level", "scope_id"} <= nested_props:
        return {"type": "string"}, is_required
    return sanitized, is_required


def _command_spec_index() -> dict[str, AnyCommandSpec]:
    specs: dict[str, AnyCommandSpec] = {}
    for manifest in MANIFESTS:
        for spec in cast("tuple[AnyCommandSpec, ...]", manifest.commands):
            specs[spec.name] = spec
    return specs


def _register_component_schema(
    components: dict[str, Any],
    preferred_name: str,
    schema: Mapping[str, Any],
) -> str:
    sanitized = _sanitize_openapi_schema(copy.deepcopy(dict(schema)))
    if preferred_name in components and components[preferred_name] == sanitized:
        return preferred_name
    name = preferred_name
    idx = 2
    while name in components and components[name] != sanitized:
        name = f"{preferred_name}{idx}"
        idx += 1
    components[name] = sanitized
    return name


def _http_body_schema_for_route(
    route: Route,
    dto_schema: Mapping[str, Any],
) -> dict[str, Any]:
    sanitized = cast("dict[str, Any]", _sanitize_openapi_schema(copy.deepcopy(dict(dto_schema))))
    props = dict(cast("Mapping[str, Any]", sanitized.get("properties", {})))
    required = list(cast("Sequence[str]", sanitized.get("required", ())))

    # Remove top-level DTO fields supplied exclusively via path/query parameters.
    param_targets = {
        target.split(".", 1)[0]
        for target in (*route.path_params.values(), *route.query_params.values())
        if "." not in target
    }
    for target in param_targets:
        props.pop(target, None)
        if target in required:
            required.remove(target)

    # If-Match supplies the optimistic concurrency version via header, so it is optional in JSON body.
    if route.if_match_to is not None and route.if_match_to in required:
        required.remove(route.if_match_to)

    if route.body == "merge_patch" and "merge_patch" in props:
        patch_schema = props["merge_patch"]
        if isinstance(patch_schema, Mapping):
            body_schema = copy.deepcopy(dict(cast("Mapping[str, Any]", patch_schema)))
            body_schema.setdefault("type", "object")
            return body_schema

    sanitized["properties"] = props
    if required:
        sanitized["required"] = required
    else:
        sanitized.pop("required", None)
    return sanitized


def _route_operation(
    route: Route,
    schemas: SchemaRegistry,
    components: dict[str, Any],
    cmd_specs: Mapping[str, AnyCommandSpec],
) -> JsonObject:
    dto_schema = schemas.get(route.dto_type.SCHEMA_URN)
    result_schema = schemas.get(route.result_type.SCHEMA_URN)

    params: list[Any] = []
    for name in _PATH_PARAM_RE.findall(route.path):
        target = route.path_params.get(name, name)
        field_schema, _ = _extract_field_schema(dto_schema, target)
        params.append({"name": name, "in": "path", "required": True, "schema": field_schema})

    for name in sorted(route.query_params):
        target = route.query_params[name]
        field_schema, is_req = _extract_field_schema(dto_schema, target)
        params.append({"name": name, "in": "query", "required": is_req, "schema": field_schema})

    if route.if_match_to is not None:
        params.append(
            {
                "name": "If-Match",
                "in": "header",
                "required": route.requires_if_match(schemas),
                "schema": {"type": "string", "pattern": r'^W/"v[1-9][0-9]*"$'},
            }
        )

    effective_idempotency = route.idempotency
    if route.command is not None:
        spec = cmd_specs.get(route.bus_name)
        if spec is not None:
            effective_idempotency = spec.idempotency
    if effective_idempotency in {IdempotencyMode.REQUIRED, IdempotencyMode.OPTIONAL}:
        params.append(
            {
                "name": "Idempotency-Key",
                "in": "header",
                "required": effective_idempotency is IdempotencyMode.REQUIRED,
                "schema": {"type": "string", "minLength": 1, "maxLength": 128},
            }
        )

    result_name = _register_component_schema(components, route.result_type.__name__, result_schema)
    op: JsonObject = {
        "operationId": route.effective_operation_id,
        "tags": list(route.tags),
        "responses": {
            str(route.success_status): {
                "description": "Success",
                "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{result_name}"}}},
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
        body_schema = _http_body_schema_for_route(route, dto_schema)
        base_req_name = (
            f"{route.dto_type.__name__}MergePatchRequest"
            if route.body == "merge_patch"
            else f"{route.dto_type.__name__}Request"
        )
        req_name = _register_component_schema(components, base_req_name, body_schema)
        op["requestBody"] = {
            "required": route.method in {"PUT", "PATCH"} or bool(body_schema.get("required")),
            "content": {media: {"schema": {"$ref": f"#/components/schemas/{req_name}"}}},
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
    idem_opt_header = {
        "name": "Idempotency-Key",
        "in": "header",
        "required": False,
        "schema": {"type": "string", "minLength": 1, "maxLength": 128},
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
        "/api/v1/workspaces/{workspace_id}/blobs": {
            "post": {
                "operationId": "artifacts_upload_blob",
                "tags": ["artifacts"],
                "parameters": [
                    {
                        "name": "workspace_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string", "format": "uuid"},
                    },
                    {
                        "name": "media_type",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                    {
                        "name": "Idempotency-Key",
                        "in": "header",
                        "required": True,
                        "schema": {"type": "string", "minLength": 1, "maxLength": 128},
                    },
                    {
                        "name": "Content-Length",
                        "in": "header",
                        "required": True,
                        "schema": {"type": "integer", "minimum": 0},
                    },
                    {
                        "name": "SKM-Expected-Digest",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    },
                    {
                        "name": "Planner-Expected-Digest",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                    },
                },
                "responses": {
                    "201": {
                        "description": "Staged blob reference",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/StagedBlobRef"}}
                        },
                    },
                    "401": _problem_response("Unauthenticated"),
                    "403": _problem_response("Forbidden"),
                    "409": _problem_response("Idempotency conflict"),
                    "411": _problem_response("Length required"),
                    "413": _problem_response("Payload too large"),
                    "415": _problem_response("Unsupported media type"),
                    "422": _problem_response("Validation failed"),
                },
            }
        },
        "/api/v1/worker/heartbeat": {
            "post": {
                "operationId": "worker_heartbeat",
                "tags": ["worker"],
                "parameters": [idem_opt_header],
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
                "parameters": [idem_opt_header],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ClaimAssignmentRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Claimed assignment or nothing_to_claim",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ClaimAssignmentResponse"}
                            }
                        },
                    },
                    "401": _problem_response("Unauthenticated"),
                    "403": _problem_response("Forbidden"),
                    "409": _problem_response("Conflict"),
                    "422": _problem_response("Validation failed"),
                },
            }
        },
        "/api/v1/worker/assignments/{assignment_id}/heartbeat": {
            "post": {
                "operationId": "worker_assignment_heartbeat",
                "tags": ["worker"],
                "parameters": [
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    idem_opt_header,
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
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    idem_opt_header,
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
                    idem_opt_header,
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
                    {"name": "assignment_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    idem_opt_header,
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
                    {
                        "name": "fencing_token",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "integer"},
                    },
                    {
                        "name": "X-Orch-Fencing-Token",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "integer", "minimum": 1},
                    },
                    {
                        "name": "X-Orch-Attempt-Id",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "format": "uuid"},
                    },
                    {
                        "name": "X-Orch-Worker-Id",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "format": "uuid"},
                    },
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
                        "name": "X-Orch-Fencing-Token",
                        "in": "header",
                        "required": True,
                        "description": "Active assignment fencing token (alias: X-Planner-Fencing-Token).",
                        "schema": {"type": "integer", "minimum": 1},
                    },
                    {
                        "name": "X-Orch-Attempt-Id",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "format": "uuid"},
                    },
                    {
                        "name": "X-Orch-Worker-Id",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", "format": "uuid"},
                    },
                    {
                        "name": "X-Orch-Stage-Record-Id",
                        "in": "header",
                        "required": False,
                        "description": "Active stage record UUID (alias: X-Planner-Stage-Record-Id).",
                        "schema": {"type": "string", "format": "uuid"},
                    },
                    {
                        "name": "X-Orch-Step-Id",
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
                        "description": "JSON-RPC 2.0 response (including notification acknowledgement)",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "401": _problem_response("Unauthenticated"),
                    "403": _problem_response("Forbidden"),
                    "409": _problem_response("Lease lost or run inactive"),
                },
            }
        },
        "/api/v1/projects/{project_id}/hooks/evaluate": {
            "post": {
                "operationId": "project_hook_evaluate",
                "tags": ["project_hooks"],
                "parameters": [
                    {
                        "name": "project_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string", "format": "uuid"},
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/PlannerHookRequest"}}
                    },
                },
                "responses": {
                    "200": {
                        "description": "Project hook evaluation decision or policy_context",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PlannerHookResponse"}
                            }
                        },
                    },
                    "401": _problem_response("Unauthenticated"),
                    "403": _problem_response("Forbidden"),
                    "422": _problem_response("Validation failed"),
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
    cmd_specs = _command_spec_index()
    components: dict[str, Any] = {
        "Problem": _problem_schema(),
        **_planner_hook_schemas(),
        **_worker_protocol_schemas(),
    }
    paths: dict[str, dict[str, Any]] = _static_paths()
    for route in routes:
        item = paths.setdefault(route.path, {})
        item[route.method.lower()] = _route_operation(route, resolved_schemas, components, cmd_specs)
    ordered_paths: dict[str, Any] = {path: paths[path] for path in sorted(paths)}
    ordered_components: dict[str, Any] = {name: components[name] for name in sorted(components)}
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
            "schemas": ordered_components,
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
