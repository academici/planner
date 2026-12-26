"""HTTP API route modules for planner (lazy exports avoid pulling server stack into CLI/SDK)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .blobs import BLOB_BODY_POLICIES, build_blob_routes
    from .core import CORE_ROUTES
    from .project_hooks import PROJECT_HOOK_BODY_POLICIES, build_project_hook_routes
    from .web import WEB_BODY_POLICIES, build_web_routes
    from .worker import WORKER_BODY_POLICIES, build_worker_routes

__all__ = [
    "BLOB_BODY_POLICIES",
    "CORE_ROUTES",
    "PROJECT_HOOK_BODY_POLICIES",
    "WEB_BODY_POLICIES",
    "WORKER_BODY_POLICIES",
    "build_blob_routes",
    "build_project_hook_routes",
    "build_web_routes",
    "build_worker_routes",
]

_EXPORTS: dict[str, tuple[str, str]] = {
    "BLOB_BODY_POLICIES": (".blobs", "BLOB_BODY_POLICIES"),
    "build_blob_routes": (".blobs", "build_blob_routes"),
    "CORE_ROUTES": (".core", "CORE_ROUTES"),
    "PROJECT_HOOK_BODY_POLICIES": (".project_hooks", "PROJECT_HOOK_BODY_POLICIES"),
    "build_project_hook_routes": (".project_hooks", "build_project_hook_routes"),
    "WEB_BODY_POLICIES": (".web", "WEB_BODY_POLICIES"),
    "build_web_routes": (".web", "build_web_routes"),
    "WORKER_BODY_POLICIES": (".worker", "WORKER_BODY_POLICIES"),
    "build_worker_routes": (".worker", "build_worker_routes"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value
