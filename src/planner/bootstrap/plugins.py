"""Control-plane plugin discovery via the ``planner.plugins`` entry-point group."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import entry_points

from planner.plugin_api import PluginManifest, validate_manifest

__all__ = [
    "ENTRY_POINT_GROUP",
    "LoadedPlugin",
    "discover_plugins",
]

ENTRY_POINT_GROUP = "planner.plugins"


@dataclass(frozen=True, slots=True)
class LoadedPlugin:
    name: str
    value: str
    manifest: PluginManifest | None = None
    error: str | None = None


def discover_plugins() -> tuple[LoadedPlugin, ...]:
    """Inspect installed ``planner.plugins`` entry points without crashing startup."""
    discovered: list[LoadedPlugin] = []
    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda item: item.name):
        try:
            loaded = ep.load()
            manifest = loaded() if callable(loaded) else loaded
            if isinstance(manifest, PluginManifest):
                validate_manifest(manifest)
                discovered.append(LoadedPlugin(name=ep.name, value=ep.value, manifest=manifest))
            else:
                discovered.append(
                    LoadedPlugin(
                        name=ep.name, value=ep.value, error="entry point did not return PluginManifest"
                    )
                )
        except Exception as exc:  # noqa: BLE001 -- isolate third-party plugin load failures
            discovered.append(LoadedPlugin(name=ep.name, value=ep.value, error=str(exc)))
    return tuple(discovered)
