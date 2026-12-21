"""Structural checks for the eight-section research brief and plain Markdown reports."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import ValidationFailed

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s]*)")
_BLOCK = re.compile(r"^## Блок (\d+)\. (DF-\d+)\b", re.MULTILINE)
_OWNER = re.compile(r"^\|[ \t]*(DF-\d+)[ \t]*\|[ \t]*\[[^]]+]\(([^)]+)\)", re.MULTILINE)
_VISUAL = re.compile(
    r"!\[|<(?:html|iframe|img|picture|video|object|embed|script|svg|canvas)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class ResearchCheck:
    kind: str
    files: tuple[str, ...]
    decisions: tuple[str, ...]


def _fail(file: Path, reason: str) -> Never:
    raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{file.name}: {reason}")


def _read(file: Path) -> str:
    if file.suffix.lower() != ".md" or not file.is_file():
        _fail(file, "expected an existing Markdown file")
    try:
        return file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValidationFailed(ErrorCode.SCHEMA_INVALID, f"{file.name}: cannot read UTF-8 Markdown") from exc


def _check_fence(file: Path, language: str, body: str, line: int, *, report: bool) -> None:
    if language == "json":
        try:
            json.loads(body)
        except (ValueError, RecursionError):
            _fail(file, f"invalid JSON in block at line {line}")
    if not report:
        return
    if language in {"html", "svg", "js", "javascript", "vega", "vega-lite", "plantuml", "dot"}:
        _fail(file, f"use fenced Mermaid for diagrams at line {line}")
    if language == "mermaid" and (not body.strip() or re.search(r"(?im)^\s*click\b|https?://|<\w", body)):
        _fail(file, f"expected nonempty textual Mermaid without embedded content at line {line}")


def _prose(file: Path, *, report: bool) -> str:
    """Ignore headings in code examples and check fenced JSON without executing anything."""
    lines = _read(file).splitlines()
    prose: list[str] = []
    fence = language = ""
    start = 0
    for number, line in enumerate(lines, start=1):
        if fence:
            stripped = line.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                body = "\n".join(lines[start : number - 1])
                _check_fence(file, language, body, start, report=report)
                fence = ""
        elif match := _FENCE.match(line):
            fence, language = match[1], match[2].lower()
            start = number
        else:
            if report and _VISUAL.search(line):
                _fail(file, f"embedded visual or HTML at line {number}, use Markdown and Mermaid")
            prose.append(line)
    if fence:
        _fail(file, f"unclosed code fence at line {start}")
    return "\n".join(prose)


def _prompt(file: Path) -> set[str]:
    text = _prose(file, report=False)
    if re.search(r"\{\{[^{}\n]+}}", text):
        _fail(file, "fill in template placeholders")
    if re.findall(r"^# (\d+)\. ", text, re.MULTILINE) != list("12345678"):
        _fail(file, "expected sections 1 through 8 in order")
    sections = re.split(r"^# \d+\. [^\n]*", text, flags=re.MULTILINE)
    for n, content in enumerate(sections[1:], 1):
        if not content.strip("- \n\t"):
            _fail(file, f"empty section {n}")
    declared = re.findall(r"^\d+\. \*\*(DF-\d+)\b", sections[1], re.MULTILINE)
    blocks = list(_BLOCK.finditer(sections[4]))
    ids = {match[2] for match in blocks}
    if not ids or ids != set(declared) or len(declared) != len(ids):
        _fail(file, "declare each DF decision once in section 1 and cover it in section 4")
    for n, block in enumerate(blocks, 1):
        end = blocks[n].start() if n < len(blocks) else len(sections[4])
        content = sections[4][block.end() : end]
        if block[1] != str(n) or not re.search(r"^\*\*Обязательный артефакт\*\*\s+.+", content, re.M):
            _fail(file, f"check numbering and required artifact for block {n} ({block[2]})")
    for marker in ("[VERIFIED]", "[ASSUMPTION]", "[UNKNOWN / NEEDS EMPIRICAL TEST]"):
        if marker not in sections[7]:
            _fail(file, f"missing {marker} in section 7")
    if "Mermaid" not in sections[8] or not re.search(r"GitHub-Flavored Markdown|\bGFM\b", sections[8]):
        _fail(file, "specify GFM and Mermaid in section 8")
    return ids


def _check_index(index: Path, owners: dict[str, str]) -> None:
    registered: dict[str, str] = {}
    for match in _OWNER.finditer(_prose(index, report=False)):
        decision, filename = match.groups()
        if decision in registered:
            _fail(index, f"duplicate row for {decision}")
        registered[decision] = filename
    for decision in sorted(owners.keys() | registered.keys()):
        if owners.get(decision) != registered.get(decision):
            _fail(index, f"check owner for {decision}, expected {owners.get(decision, 'no entry')}")


def _report(file: Path, prompt: Path | None) -> None:
    text = _prose(file, report=True)
    headings = re.findall(r"^## (\d+)\. \S", text, re.MULTILINE)
    if not headings or any(n != str(i) for i, n in enumerate(headings, 1)):
        _fail(file, "expected consecutively numbered report headings starting with ## 1.")
    if prompt is not None:
        source = prompt / file.name if prompt.is_dir() else prompt
        expected = re.findall(r"^- `(## \d+\. [^`\n]+)`$", _prose(source, report=False), re.MULTILINE)
        if not expected:
            _fail(source, "missing report outline in prompt")
        actual = re.findall(r"^## .+", text, re.MULTILINE)
        if actual != expected:
            _fail(file, f"report headings do not match {source.name} (expected {len(expected)} sections)")


def check_documents(path: Path, *, report: bool, against: Path | None = None) -> ResearchCheck:
    if against is not None and (not report or (path.is_dir() and not against.is_dir())):
        _fail(path, "--against requires --report and matching file or directory inputs")
    files = [path]
    if path.is_dir():
        files = sorted(
            p
            for p in path.glob("*.md")
            if p.name not in {"README.md", "INDEX.md"} and (report or re.match(r"\d+-", p.name))
        )
    if not files:
        _fail(path, "no matching Markdown files")
    owners: dict[str, str] = {}
    for file in files:
        if report:
            _report(file, against)
        else:
            for decision in sorted(_prompt(file)):
                if decision in owners:
                    _fail(file, f"{decision} already owned by {owners[decision]}")
                owners[decision] = file.name
    index = path / "INDEX.md"
    if not report and path.is_dir() and (len(files) > 1 or index.exists()):
        _check_index(index, owners)
    return ResearchCheck(
        "report" if report else "prompt", tuple(p.name for p in files), tuple(sorted(owners))
    )
