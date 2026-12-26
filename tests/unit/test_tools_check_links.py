"""Unit tests for tools/check_links.py."""

from __future__ import annotations

from pathlib import Path

from tools.check_links import check_links, extract_anchors, github_slug


def test_github_slug_and_duplicate_anchors() -> None:
    assert github_slug("Hello, World! (v1)") == "hello-world-v1"
    doc = "# Overview\n## Setup\n## Setup\n```md\n## Ignored Heading\n```\n"
    anchors = extract_anchors(doc)
    assert anchors == {"overview", "setup", "setup-1"}


def test_check_links_valid_and_skips_fenced_and_external(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n\n## Deep Dive\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "# Repo\n\n"
        "See [guide](docs/guide.md#deep-dive) and [local](#repo).\n"
        "External [site](https://example.com/404) and `inline [bad](missing.md)`.\n"
        "```markdown\n"
        "[fenced](does-not-exist.md)\n"
        "```\n",
        encoding="utf-8",
    )
    assert check_links(tmp_path, ("README.md", "docs")) == []


def test_check_links_reports_broken_file_anchor_and_escape(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "[missing](docs/nope.md)\n[bad-anchor](docs/guide.md#unknown)\n[escape](../../outside.md)\n",
        encoding="utf-8",
    )
    errors = check_links(tmp_path, ("README.md", "docs"))
    assert len(errors) == 3
    assert any("broken link target" in e for e in errors)
    assert any("broken anchor #unknown" in e for e in errors)
    assert any("escapes repository root" in e for e in errors)
