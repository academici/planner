#!/usr/bin/env python3
"""Read-only structural preflight on an exported planner specification. No server, worker or hooks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

from planner.kernel.errors import PlannerError
from planner.modules.planning.domain.calibration import PRESETS, calibration_findings, resolve_calibration
from planner.modules.planning.domain.compile_graph import compile_execution_graph
from planner.modules.planning.domain.identity import assign_missing_ids
from planner.modules.planning.domain.specification import from_document
from planner.modules.planning.domain.validation import rules_readiness
from planner.modules.planning.domain.validation.context import ValidationContext
from planner.modules.planning.generated.documents import specification_doc_from_json
from planner.platform.system_clock import SystemClock
from planner.platform.system_ids import Uuid7Generator


def audit(document: dict[str, Any], preset: str | None = None) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise ValueError("Expected a JSON specification object")
    typed = specification_doc_from_json(document)
    numbered, _ = assign_missing_ids(cast("Any", typed), Uuid7Generator(SystemClock()))
    spec, issues = from_document(numbered)
    calibration = resolve_calibration(spec, {"preset": preset} if preset else {})
    graph = compile_execution_graph(spec)
    keys = graph.topological_order
    # These rules need only the in-memory specification and its document pointers.
    ctx = ValidationContext(
        spec=spec,
        document=numbered,
        project_mounts=frozenset(),
        known_identities={},
        file_versions={},
        known_skills=None,
        runtime_catalog=None,
        project_plans={},
        now=SystemClock().now(),
        settings={},
    )
    local = [f for rule in rules_readiness.RULES for f in rule(ctx)]
    findings = [
        {"code": f.code, "severity": f.severity.value, "message": f.message} for f in (*issues, *local)
    ]
    findings.extend(calibration_findings(graph, keys, calibration, spec))
    return {
        "calibration": calibration.snapshot(),
        "items": len(spec.items),
        "units": len(spec.units),
        "edges_including_gates": len(graph.edges),
        "order_including_gates": list(keys),
        "findings": findings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("--preset", choices=tuple(PRESETS))
    args = parser.parse_args()
    try:
        report = audit(json.loads(args.spec.read_text(encoding="utf-8")), args.preset)
    except (OSError, ValueError, TypeError, KeyError, PlannerError) as exc:
        sys.stderr.write(f"Invalid specification: {exc}\n")
        return 2
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return int(any(f["severity"] == "error" for f in report["findings"]))


if __name__ == "__main__":
    raise SystemExit(main())
