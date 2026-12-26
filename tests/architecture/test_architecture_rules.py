"""AST-enforced architectural boundaries, layer rules, and file-hygiene checks."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src" / "planner"

BANNED_FILENAMES = frozenset({"utils.py", "helpers.py", "misc.py", "common.py"})
MAX_FILE_LINES = 900

# Explicit, documented exceptions for files currently just above MAX_FILE_LINES.
# Every entry MUST still exist and exceed MAX_FILE_LINES so stale entries fail CI.
LINE_COUNT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "src/planner/orch_compat.py",
        "src/planner/entrypoints/api/openapi.py",
        "src/planner/adapters/postgres/execution/repositories.py",
    }
)

_KERNEL_FORBIDDEN = frozenset(
    {
        "platform",
        "plugin_api",
        "application_bus",
        "modules",
        "adapters",
        "bootstrap",
        "entrypoints",
        "sdk",
        "background",
    }
)
_PLATFORM_ALLOWED = frozenset({"kernel", "platform"})
_PLUGIN_API_ALLOWED = frozenset({"kernel", "plugin_api"})
_BUS_ALLOWED = frozenset({"kernel", "platform", "application_bus"})
_ADAPTERS_FORBIDDEN = frozenset({"bootstrap", "entrypoints"})
_DOMAIN_FORBIDDEN = frozenset({"adapters", "entrypoints", "bootstrap", "application_bus"})
_ENTRYPOINTS_FORBIDDEN_MODULE_PARTS = frozenset({"domain", "application", "ports"})


def _resolve_import_targets(path: Path, src_root: Path, node: ast.stmt) -> list[str]:
    """Return absolute ``planner.*`` dotted module targets for an import statement."""
    targets: list[str] = []
    if isinstance(node, ast.Import):
        targets.extend(
            alias.name for alias in node.names if alias.name == "planner" or alias.name.startswith("planner.")
        )
    elif isinstance(node, ast.ImportFrom):
        if node.level == 0:
            if node.module and (node.module == "planner" or node.module.startswith("planner.")):
                targets.append(node.module)
                targets.extend(f"{node.module}.{alias.name}" for alias in node.names)
        else:
            rel_parts = list(path.relative_to(src_root).with_suffix("").parts)
            if rel_parts and rel_parts[-1] == "__init__":
                rel_parts.pop()
            # level 1 = current package, level 2 = parent package, etc.
            ascend = node.level - 1
            if ascend <= len(rel_parts):
                base_parts = rel_parts[: len(rel_parts) - ascend]
                base = ".".join(["planner", *base_parts])
                if node.module:
                    full = f"{base}.{node.module}"
                    targets.append(full)
                    targets.extend(f"{full}.{alias.name}" for alias in node.names)
                else:
                    targets.extend(f"{base}.{alias.name}" for alias in node.names)
    return targets


def _module_prefix(parts: tuple[str, ...]) -> str | None:
    return parts[0] if parts else None


def _check_layer_imports(src_root: Path) -> list[str]:
    violations: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        if "generated" in path.parts:
            continue
        rel = path.relative_to(src_root)
        parts = rel.parts
        top = _module_prefix(parts)
        rel_str = path.as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel_str)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for target in _resolve_import_targets(path, src_root, node):
                tparts = target.split(".")
                if len(tparts) < 2 or tparts[0] != "planner":
                    continue
                target_top = tparts[1]
                loc = f"{rel.as_posix()}:{node.lineno} -> {target}"

                if top == "kernel" and target_top in _KERNEL_FORBIDDEN:
                    violations.append(f"kernel layer leak: {loc}")
                elif top == "platform" and target_top not in _PLATFORM_ALLOWED:
                    violations.append(f"platform layer leak: {loc}")
                elif top == "plugin_api" and target_top not in _PLUGIN_API_ALLOWED:
                    violations.append(f"plugin_api layer leak: {loc}")
                elif top == "application_bus" and target_top not in _BUS_ALLOWED:
                    violations.append(f"application_bus layer leak: {loc}")
                elif top == "adapters" and target_top in _ADAPTERS_FORBIDDEN:
                    violations.append(f"adapters layer leak: {loc}")
                elif (
                    top == "modules"
                    and len(parts) >= 4
                    and parts[2] == "domain"
                    and target_top in _DOMAIN_FORBIDDEN
                ):
                    violations.append(f"module domain layer leak: {loc}")
                elif (
                    top == "modules"
                    and len(parts) >= 3
                    and target_top == "modules"
                    and len(tparts) >= 4
                    and tparts[2] != parts[1]
                    and tparts[3] != "public"
                ):
                    violations.append(f"cross-module non-public import: {loc}")
                elif (
                    top == "entrypoints"
                    and target_top == "modules"
                    and len(tparts) >= 4
                    and tparts[3] in _ENTRYPOINTS_FORBIDDEN_MODULE_PARTS
                ):
                    violations.append(f"entrypoint internal module import: {loc}")
    return violations


def _check_no_private_conn(src_root: Path) -> list[str]:
    violations: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        if rel.startswith("adapters/postgres/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_conn":
                violations.append(f"private _conn access outside adapters/postgres: {rel}:{node.lineno}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "_conn"
            ):
                violations.append(f"getattr(_conn) outside adapters/postgres: {rel}:{node.lineno}")
    return violations


def _check_banned_filenames(src_root: Path) -> list[str]:
    return [
        path.relative_to(src_root).as_posix()
        for path in sorted(src_root.rglob("*.py"))
        if path.name in BANNED_FILENAMES
    ]


def _check_file_sizes(repo_root: Path, src_root: Path, allowlist: frozenset[str]) -> list[str]:
    violations: list[str] = []
    seen_over: set[str] = set()
    for path in sorted(src_root.rglob("*.py")):
        if "generated" in path.parts:
            continue
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        rel = path.relative_to(repo_root).as_posix()
        if line_count > MAX_FILE_LINES:
            seen_over.add(rel)
            if rel not in allowlist:
                violations.append(f"file exceeds {MAX_FILE_LINES} lines ({line_count}): {rel}")
    violations.extend(
        f"stale line-count allowlist entry (missing or <= {MAX_FILE_LINES}): {stale}"
        for stale in sorted(allowlist - seen_over)
    )
    return violations


def test_layer_and_module_boundaries() -> None:
    violations = _check_layer_imports(SRC_ROOT)
    assert not violations, "Architectural import violations:\n" + "\n".join(violations)


def test_no_private_conn_access_outside_postgres_adapter() -> None:
    violations = _check_no_private_conn(SRC_ROOT)
    assert not violations, "\n".join(violations)


def test_no_grab_bag_filenames() -> None:
    violations = _check_banned_filenames(SRC_ROOT)
    assert not violations, f"Banned grab-bag filenames found: {violations}"


def test_handwritten_file_size_ceiling() -> None:
    violations = _check_file_sizes(ROOT, SRC_ROOT, LINE_COUNT_ALLOWLIST)
    assert not violations, "\n".join(violations)


def test_architecture_rules_reject_deliberate_violations(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "planner"
    for sub in (
        "kernel",
        "platform",
        "plugin_api",
        "application_bus",
        "adapters",
        "entrypoints",
        "modules/alpha/domain",
        "modules/beta/domain",
    ):
        (pkg / sub).mkdir(parents=True)

    (pkg / "kernel" / "bad.py").write_text("from planner.platform import x\n", encoding="utf-8")
    (pkg / "platform" / "bad.py").write_text("from planner.modules.alpha import public\n", encoding="utf-8")
    (pkg / "plugin_api" / "bad.py").write_text("from planner.adapters import x\n", encoding="utf-8")
    (pkg / "application_bus" / "bad.py").write_text("from planner.modules.alpha import x\n", encoding="utf-8")
    (pkg / "adapters" / "bad.py").write_text("from planner.entrypoints.api import app\n", encoding="utf-8")
    (pkg / "modules" / "alpha" / "domain" / "bad.py").write_text(
        "from planner.modules.beta.domain import secret\nfrom planner.adapters.postgres import pool\n",
        encoding="utf-8",
    )
    (pkg / "entrypoints" / "bad.py").write_text(
        "from planner.modules.alpha.domain import model\n"
        "def f(uow):\n    return getattr(uow, '_conn', None)\n",
        encoding="utf-8",
    )
    (pkg / "kernel" / "helpers.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "kernel" / "huge.py").write_text("\n".join("x = 1" for _ in range(MAX_FILE_LINES + 1)) + "\n")

    layer_violations = _check_layer_imports(pkg)
    assert any("kernel layer leak" in v for v in layer_violations)
    assert any("platform layer leak" in v for v in layer_violations)
    assert any("plugin_api layer leak" in v for v in layer_violations)
    assert any("application_bus layer leak" in v for v in layer_violations)
    assert any("adapters layer leak" in v for v in layer_violations)
    assert any("cross-module non-public import" in v for v in layer_violations)
    assert any("module domain layer leak" in v for v in layer_violations)
    assert any("entrypoint internal module import" in v for v in layer_violations)

    assert _check_no_private_conn(pkg)
    assert _check_banned_filenames(pkg) == ["kernel/helpers.py"]
    size_violations = _check_file_sizes(tmp_path, pkg, frozenset({"src/planner/kernel/stale.py"}))
    assert any("kernel/huge.py" in v for v in size_violations)
    assert any("stale line-count allowlist" in v for v in size_violations)
