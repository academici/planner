"""Lightweight deterministic code generator for planner OpenAPI 3.1, Python, and TypeScript contracts.

``--check`` renders in memory and exits non-zero on any drift without writing files.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from tools.codegen import (  # noqa: E402
    CodegenError,
    load_schema_bundle,
    render_python_contracts,
    render_typescript_contracts,
    render_typescript_errors,
    render_typescript_routes,
)

from planner.entrypoints.api.openapi import build_openapi_document, render_openapi_json  # noqa: E402

__all__ = ["OPENAPI_OUTPUT", "TYPESCRIPT_DIR", "generate", "main", "outputs"]

OPENAPI_OUTPUT = Path("src/planner/entrypoints/api/openapi.json")
TYPESCRIPT_DIR = Path("web/src/api/generated")
PYTHON_CONTRACTS_OUTPUT = Path("contracts_generated.py")


def outputs(
    root: Path = ROOT,
    *,
    only: str | None = None,
    out_dir: Path | None = None,
) -> dict[Path, str]:
    """Compute all deterministic rendered artifacts in memory."""
    result: dict[Path, str] = {}
    bundle = load_schema_bundle(root)

    if only in (None, "openapi"):
        target = (out_dir / "openapi.json") if out_dir is not None else OPENAPI_OUTPUT
        result[target] = render_openapi_json()

    has_web = (root / "web/package.json").is_file()
    if only == "typescript" or (only is None and has_web):
        openapi_doc = build_openapi_document()
        ts_base = out_dir if out_dir is not None else TYPESCRIPT_DIR
        result[ts_base / "contracts.ts"] = render_typescript_contracts(bundle)
        result[ts_base / "errors.ts"] = render_typescript_errors()
        result[ts_base / "openapi.ts"] = render_typescript_routes(openapi_doc)

    if only == "python":
        py_target = (out_dir / PYTHON_CONTRACTS_OUTPUT) if out_dir is not None else PYTHON_CONTRACTS_OUTPUT
        result[py_target] = render_python_contracts(bundle)

    return result


def generate(
    root: Path = ROOT,
    *,
    check: bool = False,
    only: str | None = None,
    out_dir: Path | None = None,
) -> list[Path]:
    """Render and optionally write generated files; return list of changed/drifted paths."""
    rendered = outputs(root, only=only, out_dir=out_dir)
    changed: list[Path] = []
    for relative, text in sorted(rendered.items()):
        path = relative if relative.is_absolute() else root / relative
        data = text.encode("utf-8")
        if path.is_file() and path.read_bytes() == data:
            continue
        changed.append(relative)
        if not check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return changed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("surface", nargs="?", choices=("openapi",))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--only", choices=("openapi", "python", "typescript"))
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.surface and args.only and args.surface != args.only:
        parser.error("surface positional argument conflicts with --only")
    try:
        changed = generate(check=args.check, only=args.surface or args.only, out_dir=args.out_dir)
    except CodegenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.check and changed:
        for path in changed:
            print(f"SCHEMA_CODEGEN_DRIFT: {path}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
