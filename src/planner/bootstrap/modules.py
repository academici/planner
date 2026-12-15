"""Module manifest table and topological module selection for planner bootstrap."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed
from planner.kernel.module_manifest import ModuleManifest
from planner.modules.access.module import MODULE as ACCESS_MODULE
from planner.modules.artifacts.module import MODULE as ARTIFACTS_MODULE
from planner.modules.context.module import MODULE as CONTEXT_MODULE
from planner.modules.execution.module import MODULE as EXECUTION_MODULE
from planner.modules.exports.module import MODULE as EXPORTS_MODULE
from planner.modules.extensions.module import MODULE as EXTENSIONS_MODULE
from planner.modules.knowledge.module import MODULE as KNOWLEDGE_MODULE
from planner.modules.learning.module import MODULE as LEARNING_MODULE
from planner.modules.planning.module import MODULE as PLANNING_MODULE
from planner.modules.policy.module import MODULE as POLICY_MODULE
from planner.modules.project_hooks.module import MODULE as PROJECT_HOOKS_MODULE
from planner.modules.runtimes.module import MODULE as RUNTIMES_MODULE
from planner.modules.settings.module import MODULE as SETTINGS_MODULE
from planner.modules.workspace.module import MODULE as WORKSPACE_MODULE

__all__ = [
    "MANIFESTS",
    "select_modules",
    "topological_order",
]

MANIFESTS: tuple[ModuleManifest, ...] = (
    ACCESS_MODULE,
    SETTINGS_MODULE,
    WORKSPACE_MODULE,
    ARTIFACTS_MODULE,
    POLICY_MODULE,
    EXTENSIONS_MODULE,
    RUNTIMES_MODULE,
    PLANNING_MODULE,
    CONTEXT_MODULE,
    EXECUTION_MODULE,
    PROJECT_HOOKS_MODULE,
    KNOWLEDGE_MODULE,
    LEARNING_MODULE,
    EXPORTS_MODULE,
)


def topological_order(manifests: Sequence[ModuleManifest]) -> tuple[ModuleManifest, ...]:
    """Return ``manifests`` in dependency-first topological order."""
    by_id = {manifest.id: manifest for manifest in manifests}
    ordered: list[ModuleManifest] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(mod_id: str) -> None:
        if mod_id in visited:
            return
        if mod_id in visiting:
            raise ValidationFailed(
                ErrorCode.DEPENDENCY_CYCLE,
                f"Module dependency cycle detected at {mod_id!r}",
                details={"module": mod_id},
            )
        visiting.add(mod_id)
        manifest = by_id[mod_id]
        for dep in manifest.depends_on:
            if dep in by_id:
                visit(dep)
        visiting.remove(mod_id)
        visited.add(mod_id)
        ordered.append(manifest)

    for manifest in manifests:
        visit(manifest.id)
    return tuple(ordered)


def select_modules(
    manifests: Sequence[ModuleManifest] = MANIFESTS,
    *,
    disabled: Iterable[str] = (),
) -> tuple[tuple[ModuleManifest, ...], frozenset[str]]:
    """Select active modules and validate that only optional modules are disabled."""
    by_id = {manifest.id: manifest for manifest in manifests}
    requested = frozenset(disabled)
    for mod_id in requested:
        manifest = by_id.get(mod_id)
        if manifest is None:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                f"Unknown module {mod_id!r}",
                details={"module": mod_id},
            )
        if not manifest.optional:
            raise ValidationFailed(
                ErrorCode.CONFIG_INVALID,
                f"Required module {mod_id!r} cannot be disabled",
                details={"module": mod_id},
            )
    effective_disabled = set(requested)
    changed = True
    while changed:
        changed = False
        for manifest in manifests:
            if manifest.id in effective_disabled:
                continue
            if any(dep in effective_disabled for dep in manifest.depends_on):
                if not manifest.optional:
                    raise ValidationFailed(
                        ErrorCode.CONFIG_INVALID,
                        f"Required module {manifest.id!r} depends on disabled module",
                        details={"module": manifest.id},
                    )
                effective_disabled.add(manifest.id)
                changed = True
    active = tuple(
        manifest for manifest in topological_order(manifests) if manifest.id not in effective_disabled
    )
    return active, frozenset(effective_disabled)
