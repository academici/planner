"""Unit tests for filesystem primitives, redaction, and structured logging event registry."""

from __future__ import annotations

import ast
import stat
from pathlib import Path

from planner.platform.fs.atomic_write import atomic_write
from planner.platform.fs.file_lock import FileLock
from planner.platform.logging.envelope import _EVENT_FIELDS, safe_fields
from planner.platform.logging.redaction import MASK, Redactor

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "planner"


def test_redactor_masks_url_userinfo_credentials() -> None:
    redactor = Redactor()
    sample = "Failed connecting to postgresql://planner_app:s3cr3tP4ss!@db.internal:5432/planner_projects"
    masked = redactor.text(sample)
    assert "s3cr3tP4ss!" not in masked
    assert MASK in masked


def test_atomic_write_enforces_mode_and_file_lock_acquires_cleanly(tmp_path: Path) -> None:
    target = tmp_path / "secret.txt"
    atomic_write(target, b"top-secret", mode=0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_bytes() == b"top-secret"

    lock_path = tmp_path / "state.lock"
    with FileLock(lock_path).hold(timeout_seconds=1.0) as lock:
        lock.assert_owned_for(lock_path)


def test_all_emitted_structured_log_events_are_registered_in_envelope() -> None:
    unregistered: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in {"debug", "info", "warning", "error"} or not node.args:
                continue
            first = node.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            event = first.value
            if "." not in event or " " in event:
                continue
            if event not in _EVENT_FIELDS:
                rel = path.relative_to(SRC_ROOT).as_posix()
                unregistered.append(f"{rel}:{node.lineno} -> {event!r}")
    assert not unregistered, "Unregistered structured log events:\n" + "\n".join(unregistered)


def test_registered_operational_log_fields_project_safely() -> None:
    projected = safe_fields(
        "background.tick.failed",
        {
            "event": "background.tick.failed",
            "level": "error",
            "service": "stall_detector",
            "error.type": "RuntimeError",
            "secret_token": "should-never-appear",
        },
    )
    assert projected["service"] == "stall_detector"
    assert projected["error.type"] == "RuntimeError"
    assert "secret_token" not in projected
