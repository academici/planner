"""Smoke tests for the planner package scaffold."""

from pathlib import Path

import planner


def test_package_imports_cleanly() -> None:
    """Verify the planner package exports a non-empty version and resolves from src."""
    assert isinstance(planner.__version__, str)
    assert planner.__version__
    assert planner.__file__ is not None
    assert Path(planner.__file__).parent.name == "planner"
