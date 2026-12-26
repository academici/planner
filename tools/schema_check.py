"""Offline schema validation, error catalog parity, OpenAPI 3.1 check, and codegen freshness."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from tools import gen  # noqa: E402
from tools.codegen import CodegenError, direction, load_schema_bundle  # noqa: E402
from tools.codegen.model import discover_schema_roots  # noqa: E402

from planner.application_bus.registry import CommandSpec  # noqa: E402
from planner.bootstrap.modules import MANIFESTS  # noqa: E402
from planner.bootstrap.schema_loader import build_schema_registry  # noqa: E402
from planner.entrypoints.api.openapi import build_openapi_document  # noqa: E402
from planner.entrypoints.api.routes.core import CORE_ROUTES  # noqa: E402
from planner.kernel.error_codes import CATALOG, ErrorCode  # noqa: E402
from planner.kernel.errors import PlannerError  # noqa: E402
from planner.platform.schema.findings import SchemaLoadError  # noqa: E402
from planner.platform.schema.registry import DRAFT_2020_12, SchemaRegistry  # noqa: E402

__all__ = ["check", "main"]

_REQUIRED_OPENAPI_PATHS = frozenset(
    {
        "/health/live",
        "/health/ready",
        "/api/v1/openapi.json",
        "/api/v1/events",
        "/api/v1/projects/{project_id}/events/stream",
        "/api/v1/workspaces/{workspace_id}/blobs",
        "/api/v1/worker/heartbeat",
        "/api/v1/worker/assignments/claim",
        "/api/v1/worker/assignments/{assignment_id}/heartbeat",
        "/api/v1/worker/assignments/{assignment_id}/mcp",
        "/api/v1/projects/{project_id}/hooks/evaluate",
        "/api/v1/projects/{project_id}/hooks/plan-guard",
        "/api/v1/runs/{run_id}/hooks/review-gate",
    }
)


def _validate_schema_roots(root: Path, errors: list[str]) -> int:
    count = 0
    for schema_root in discover_schema_roots(root):
        try:
            reg = SchemaRegistry.load(schema_root, validate=True)
            count += len(reg.urns())
        except SchemaLoadError as exc:
            errors.extend(
                f"SCHEMA_INVALID {problem.path}{problem.issue.pointer}: {problem.issue.message}"
                for problem in exc.problems
            )
    return count


def _validate_bundle(root: Path, errors: list[str]) -> int:
    bundle = load_schema_bundle(root)
    for urn, doc in bundle.documents.items():
        if doc.content.get("$schema") != DRAFT_2020_12:
            errors.append(f"SCHEMA_DIALECT {doc.rel_path}: expected {DRAFT_2020_12}")
        try:
            direction(urn)
        except ValueError as exc:
            errors.append(str(exc))
    for route in CORE_ROUTES:
        for model in (route.dto_type, route.result_type):
            urn = str(model.SCHEMA_URN)
            if urn not in bundle.documents:
                errors.append(f"CODEGEN_MISSING_DTO_SCHEMA {urn}")
    return len(bundle.documents)


def _validate_registered_events(registry: SchemaRegistry, errors: list[str]) -> int:
    event_urns = [urn for urn in sorted(registry.urns()) if ":event:" in urn]
    for urn in event_urns:
        schema = registry.get(urn)
        props = schema.get("properties")
        if not isinstance(props, Mapping) or not props:
            errors.append(f"EVENT_SCHEMA_EMPTY {urn}: event schema lacks typed properties")
    return len(event_urns)


def _validate_error_catalog(errors: list[str]) -> int:
    errors.extend(f"ERROR_CATALOG_MISSING {code.value}" for code in ErrorCode if code not in CATALOG)
    errors.extend(
        f"ERROR_STATUS_INVALID {code.value}: {info.http_status}"
        for code, info in CATALOG.items()
        if info.http_status != 200 and not 400 <= info.http_status <= 599
    )
    return len(CATALOG)


def _validate_openapi_operations(paths: Mapping[str, Any], errors: list[str]) -> None:
    seen_ops: dict[str, str] = {}
    for path, item in sorted(paths.items()):
        if not isinstance(item, Mapping):
            continue
        for method, op in sorted(cast("Mapping[str, Any]", item).items()):
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            op_id = cast("Mapping[str, Any]", op).get("operationId")
            if not isinstance(op_id, str) or not op_id:
                errors.append(f"OPENAPI_MISSING_OPERATION_ID {method.upper()} {path}")
                continue
            if op_id in seen_ops:
                errors.append(
                    f"OPENAPI_DUPLICATE_OPERATION_ID {op_id} on {method.upper()} {path} and {seen_ops[op_id]}"
                )
            else:
                seen_ops[op_id] = f"{method.upper()} {path}"


def _validate_openapi(errors: list[str]) -> int:
    doc = build_openapi_document()
    if doc.get("openapi") != "3.1.0":
        errors.append(f"OPENAPI_VERSION expected 3.1.0, got {doc.get('openapi')!r}")
    paths = cast("dict[str, Any]", doc.get("paths", {}))
    errors.extend(
        f"OPENAPI_MISSING_PATH {req}" for req in sorted(_REQUIRED_OPENAPI_PATHS) if req not in paths
    )
    _validate_openapi_operations(paths, errors)

    cmd_specs = {
        spec.name: spec
        for manifest in MANIFESTS
        for spec in manifest.commands
        if isinstance(spec, CommandSpec)
    }
    for route in CORE_ROUTES:
        if route.command is not None:
            spec = cmd_specs.get(route.bus_name)
            if spec is not None and route.idempotency != spec.idempotency:
                errors.append(
                    f"ROUTE_IDEMPOTENCY_MISMATCH {route.method} {route.path}: "
                    f"route={route.idempotency.value} spec={spec.idempotency.value}"
                )

    components = cast("dict[str, Any]", doc.get("components", {}))
    schemas = cast("dict[str, Any]", components.get("schemas", {}))
    if "Problem" not in schemas:
        errors.append("OPENAPI_MISSING_SCHEMA Problem")
    errors.extend(
        f"OPENAPI_MISSING_RESULT_SCHEMA {route.result_type.__name__}"
        for route in CORE_ROUTES
        if route.result_type.__name__ not in schemas
    )
    return len(paths)


def check(root: Path = ROOT) -> dict[str, Any]:
    """Run all offline schema, error catalog, OpenAPI 3.1, and codegen freshness checks."""
    errors: list[str] = []
    packaged_count = _validate_schema_roots(root, errors)
    bundle_count = _validate_bundle(root, errors)
    registry = build_schema_registry(MANIFESTS)
    event_count = _validate_registered_events(registry, errors)
    error_count = _validate_error_catalog(errors)
    openapi_paths = _validate_openapi(errors)
    errors.extend(f"GEN_STALE {path}" for path in gen.generate(root, check=True))
    return {
        "ok": not errors,
        "errors": errors,
        "packaged_schemas": packaged_count,
        "bundle_schemas": bundle_count,
        "registered_contracts": len(registry.urns()),
        "validated_events": event_count,
        "error_codes": error_count,
        "openapi_paths": openapi_paths,
    }


def main(argv: Sequence[str] | None = None, *, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = check(root)
    except (OSError, ValueError, CodegenError, SchemaLoadError, PlannerError) as exc:
        report = {"ok": False, "errors": [str(exc)]}
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for error in report["errors"]:
            print(error, file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
