"""Diff-aware local preflight runner for touched repository areas."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise FileNotFoundError(f"Required executable not found on PATH: {name}")
    return found


def _touched_paths() -> list[str]:
    proc = subprocess.run(
        [_require_tool("git"), "status", "--porcelain"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    paths: list[str] = []
    for raw in proc.stdout.splitlines():
        if len(raw) < 4:
            continue
        entry = raw[3:]
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1]
        paths.append(entry.strip().strip('"'))
    return sorted(set(paths))


def _run(cmd: list[str], *, cwd: Path = ROOT) -> int:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=cwd, check=False).returncode


def main() -> int:
    """Run targeted checks based on touched paths in the working tree."""
    paths = _touched_paths()
    if not paths:
        print("check_touched: working tree is clean")
        return 0

    py_touched = any(
        p.startswith(("src/", "tests/", "tools/", "scripts/")) or p == "pyproject.toml" for p in paths
    )
    sql_or_schema = any(
        p.endswith(".sql") or "/schemas/" in p or p.startswith(("tools/gen", "tools/schema")) for p in paths
    )
    web_touched = any(p.startswith("web/") for p in paths)
    docs_touched = any(p.endswith(".md") for p in paths)
    ci_touched = any(p.startswith(".github/") for p in paths)

    commands: list[tuple[list[str], Path]] = []
    make_bin = _require_tool("make")
    if py_touched:
        commands.append(([make_bin, "fmt-check", "lint", "typecheck", "arch"], ROOT))
    if sql_or_schema:
        commands.append(([make_bin, "schema-check"], ROOT))
    if docs_touched:
        commands.append(([make_bin, "docs-check"], ROOT))
    if web_touched:
        commands.append(([_require_tool("npm"), "run", "check"], ROOT / "web"))
    if ci_touched:
        if actionlint := shutil.which("actionlint"):
            commands.append(([actionlint], ROOT))
        if zizmor := shutil.which("zizmor"):
            commands.append(([zizmor, "--persona", "regular", ".github"], ROOT))

    if not commands:
        print(f"check_touched: no mapped checks for {len(paths)} touched file(s)")
        return 0

    for cmd, cwd in commands:
        code = _run(cmd, cwd=cwd)
        if code != 0:
            return code
    print("check_touched: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
