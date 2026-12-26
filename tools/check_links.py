"""Offline Markdown relative link and GitHub heading-anchor verifier."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TARGETS: tuple[str, ...] = (
    "README.md",
    "AGENTS.md",
    "docs",
    ".agents/guidelines",
)

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_INLINE_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_REF_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(\S+)")
_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_SKIP_SCHEMES = ("http://", "https://", "mailto:", "data:", "tel:")


def github_slug(heading: str) -> str:
    """Compute a GitHub-compatible heading anchor slug."""
    text = heading.strip().lower()
    # Strip simple markdown formatting inside headings.
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"[*_~]", "", text)
    return "".join("-" if ch == " " else ch for ch in text if ch.isalnum() or ch in (" ", "-", "_"))


def extract_anchors(text: str) -> set[str]:
    """Return all GitHub-style heading anchors in a Markdown document."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    fence: str | None = None
    for line in text.splitlines():
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        m_heading = _HEADING_RE.match(line)
        if not m_heading:
            continue
        base = github_slug(m_heading.group(2))
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        anchors.add(base if seen == 0 else f"{base}-{seen}")
    return anchors


def iter_links(text: str) -> list[tuple[int, str]]:
    """Return ``(line_no, raw_target)`` pairs from Markdown, skipping fenced code blocks."""
    results: list[tuple[int, str]] = []
    fence: str | None = None
    for line_no, line in enumerate(text.splitlines(), start=1):
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        m_ref = _REF_DEF_RE.match(line)
        if m_ref:
            results.append((line_no, m_ref.group(1).strip("<>")))
            continue
        cleaned = _CODE_SPAN_RE.sub("", line)
        for m_link in _INLINE_LINK_RE.finditer(cleaned):
            raw = m_link.group(1).strip()
            if raw.startswith("<") and ">" in raw:
                target = raw[1 : raw.index(">")]
            else:
                target = raw.split()[0] if raw else ""
            if target:
                results.append((line_no, target))
    return results


def collect_markdown_files(root: Path, targets: tuple[str, ...] = DEFAULT_TARGETS) -> list[Path]:
    """Collect existing Markdown files from the configured target paths."""
    files: list[Path] = []
    for entry in targets:
        path = root / entry
        if path.is_file() and path.suffix == ".md":
            files.append(path)
        elif path.is_dir():
            files.extend(sorted(p for p in path.rglob("*.md") if p.is_file()))
    return files


def check_links(root: Path, targets: tuple[str, ...] = DEFAULT_TARGETS) -> list[str]:
    """Validate relative links and heading anchors across Markdown files under ``root``."""
    root_resolved = root.resolve()
    md_files = collect_markdown_files(root_resolved, targets)
    anchor_cache: dict[Path, set[str]] = {}
    errors: list[str] = []

    def anchors_for(path: Path) -> set[str]:
        cached = anchor_cache.get(path)
        if cached is None:
            cached = extract_anchors(path.read_text(encoding="utf-8"))
            anchor_cache[path] = cached
        return cached

    for md_file in md_files:
        text = md_file.read_text(encoding="utf-8")
        rel_src = md_file.relative_to(root_resolved).as_posix()
        for line_no, raw_target in iter_links(text):
            if raw_target.startswith(_SKIP_SCHEMES) or raw_target.startswith("file://"):
                continue
            path_part, _, fragment = raw_target.partition("#")
            path_part = unquote(path_part)
            fragment = unquote(fragment)

            if not path_part:
                target_file = md_file
            else:
                candidate = (md_file.parent / path_part).resolve()
                try:
                    candidate.relative_to(root_resolved)
                except ValueError:
                    errors.append(f"{rel_src}:{line_no}: link escapes repository root: {raw_target}")
                    continue
                if not candidate.exists():
                    errors.append(f"{rel_src}:{line_no}: broken link target: {raw_target}")
                    continue
                target_file = candidate

            if fragment:
                if target_file.is_dir():
                    errors.append(
                        f"{rel_src}:{line_no}: anchor #{fragment} points to directory: {raw_target}"
                    )
                    continue
                if target_file.suffix.lower() == ".md" and fragment not in anchors_for(target_file):
                    errors.append(f"{rel_src}:{line_no}: broken anchor #{fragment} in {raw_target}")
    return errors


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = argv if argv is not None else sys.argv[1:]
    targets = tuple(args) if args else DEFAULT_TARGETS
    errors = check_links(ROOT, targets)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"check_links: {len(errors)} broken link(s) found", file=sys.stderr)
        return 1
    checked = collect_markdown_files(ROOT, targets)
    print(f"check_links: ok ({len(checked)} markdown files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
