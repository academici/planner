"""Provider-neutral project planner control plane for ``academici/planner``."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("academici-planner")
except PackageNotFoundError:
    __version__ = "0.1.0"

__all__ = ["__version__"]
