"""Offline research authoring and report preflight."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Never

import pytest

from planner.entrypoints.cli.main import main
from planner.modules.extensions.public import load_builtin_resources


def _offline(*_args: object) -> Never:
    pytest.fail("research commands should not load a backend")


def _run(home: Path, *args: str, ok: bool = True) -> str:
    out, err = io.StringIO(), io.StringIO()
    result = main(
        ["research", *args], home=home, environ={}, stdout=out, stderr=err, backend_factory=_offline
    )
    if ok:
        assert result == 0, err.getvalue()
        assert not err.getvalue()
        return out.getvalue()
    assert result != 0
    assert not out.getvalue()
    return err.getvalue()


def _prompt(home: Path) -> str:
    return re.sub(r"\{\{[^{}]+}}", "Пример", _run(home, "template"))


def test_research_packaged_resources_are_explicit_and_offline(tmp_path: Path) -> None:
    skill = load_builtin_resources().skill("research")
    assert b"user_only = true" in skill.files["manifest.toml"]
    assert b"allow_implicit_invocation: false" in skill.files["agents/openai.yaml"]
    assert _run(tmp_path, "template").encode() == skill.files["assets/prompt.md"]
    assert _run(tmp_path, "guide").encode() == skill.files["references/DEEP-RESEARCH-PROMPT-GUIDELINE.md"]
    assert not list(tmp_path.iterdir())


def test_research_series_binds_each_decision_to_one_prompt(tmp_path: Path) -> None:
    prompt = _prompt(tmp_path)
    one, two, index = (tmp_path / name for name in ("01-a.md", "02-b.md", "INDEX.md"))
    one.write_text(prompt, encoding="utf-8")
    two.write_text(prompt, encoding="utf-8")
    assert "DF-01 already owned" in _run(tmp_path, "check", str(tmp_path), ok=False)
    two.write_text(prompt.replace("DF-0", "DF-1"), encoding="utf-8")
    assert "INDEX.md" in _run(tmp_path, "check", str(tmp_path), ok=False)
    rows = "".join(
        f"| DF-{i}{j} | [{i + 1}]({name}) |\n"
        for i, name in enumerate((one.name, two.name))
        for j in range(1, 5)
    )
    index.write_text(rows.replace("02-b.md", "01-a.md"), encoding="utf-8")
    assert "DF-11" in _run(tmp_path, "check", str(tmp_path), ok=False)
    index.write_text(rows, encoding="utf-8")
    out = io.StringIO()
    assert (
        main(
            ["--json", "research", "check", str(tmp_path)],
            home=tmp_path,
            environ={},
            stdout=out,
            backend_factory=_offline,
        )
        == 0
    )
    result = json.loads(out.getvalue())["data"]
    assert result["files"] == ["01-a.md", "02-b.md"]
    assert len(result["decisions"]) == 8


def test_research_prompt_checks_template_and_artifacts(tmp_path: Path) -> None:
    file = tmp_path / "draft.md"
    file.write_text(_run(tmp_path, "template"), encoding="utf-8")
    assert "placeholders" in _run(tmp_path, "check", str(file), ok=False)
    prompt = _prompt(tmp_path)
    file.write_text(prompt.replace("# 5. ", "# 6. "), encoding="utf-8")
    assert "sections" in _run(tmp_path, "check", str(file), ok=False)
    file.write_text(prompt.replace("**Обязательный артефакт**", "", 1), encoding="utf-8")
    assert "DF-01" in _run(tmp_path, "check", str(file), ok=False)


@pytest.mark.parametrize(
    "broken",
    [
        "![external](image.png)",
        "<svg></svg>",
        "<canvas>",
        "```html\n<div>\n```",
        "```json\n{invalid}\n```",
        "```mermaid\nA --> B",
        "## 3. Out of order",
        "```mermaid\nflowchart LR\nclick A callback\n```",
    ],
)
def test_research_rejects_malformed_reports(tmp_path: Path, broken: str) -> None:
    file = tmp_path / "report.md"
    file.write_text("## 1. Heading\nprivate content\n" + broken, encoding="utf-8")
    error = _run(tmp_path, "check", "--report", str(file), ok=False)
    assert file.name in error
    assert "private content" not in error


def test_research_report_can_match_prompt_outline(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    prompt = _prompt(tmp_path)
    (tmp_path / "01-prompt.md").write_text(prompt, encoding="utf-8")
    file = reports / "01-prompt.md"
    titles = re.findall(r"^- `(## .+)`$", prompt, re.MULTILINE)
    file.write_text("\n".join(titles[:-1]), encoding="utf-8")
    args = ("check", "--report", str(reports), "--against", str(tmp_path))
    assert "expected 10 sections" in _run(tmp_path, *args, ok=False)
    file.write_text(
        "\n".join(titles) + "\n```mermaid\nflowchart LR\nA --> B\n```\n~~~text\n## 777. Example\n~~~",
        encoding="utf-8",
    )
    assert "1 report" in _run(tmp_path, *args)
