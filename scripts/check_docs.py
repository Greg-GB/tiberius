#!/usr/bin/env python3
"""check_docs: every relative link and anchor in the repo's markdown must resolve.

The README's doc index, the harness guides, and the design docs cross-link
each other heavily — link rot is silent, so this makes it loud. Runs in CI on
every push; run it locally the same way:

    python3 scripts/check_docs.py

Checks:
  - relative file links in all *.md (fenced code blocks are skipped — they
    contain example markdown, not links)
  - in-page and cross-file #anchor targets, matched against GitHub's heading
    slug rules (lowercase, punctuation dropped, spaces -> hyphens, duplicates
    suffixed -1, -2, ...)

Exits non-zero with a report of every broken target.
"""

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "node_modules", "__pycache__", "build", "build-fuzz", ".venv", "dist"}

LINK = re.compile(r"\]\(([^)\s]+)\)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def slug(text: str) -> str:
    """GitHub's heading slug: strip inline markup, lowercase, drop punctuation
    other than hyphens/underscores, spaces -> hyphens."""
    text = re.sub(r"[`*_]", "", text)          # inline code / emphasis marks
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links -> label
    text = text.lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", "-", text.strip())


def anchors_of(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    out: set[str] = set()
    in_fence = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = HEADING.match(line)
        if not m:
            continue
        base = slug(m.group(2))
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.add(base if n == 0 else f"{base}-{n}")
    return out


def md_files():
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in sorted(files):
            if f.endswith(".md"):
                yield Path(root) / f


def links_of(path: Path):
    """Yield (link_text, line_no) for every markdown link outside code fences."""
    in_fence = False
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in LINK.finditer(line):
            yield m.group(1), i


def main() -> int:
    problems: list[str] = []
    checked = 0
    for path in md_files():
        rel = path.relative_to(ROOT)
        anchors = None  # lazily computed per file (only when an anchor is seen)
        for link, lineno in links_of(path):
            if link.startswith(("http://", "https://", "mailto:", "#")) or link.startswith("//"):
                # absolute URLs and pure-page anchors are fine; bare #x inside
                # the same file is checked below via the "#" branch
                if link.startswith("#"):
                    if anchors is None:
                        anchors = anchors_of(path)
                    if link[1:] not in anchors:
                        problems.append(f"{rel}:{lineno}: missing anchor {link}")
                    checked += 1
                continue
            target, _, anchor = link.partition("#")
            if target == "":
                if anchors is None:
                    anchors = anchors_of(path)
                if anchor not in anchors:
                    problems.append(f"{rel}:{lineno}: missing anchor {link}")
                checked += 1
                continue
            tgt = (path.parent / target).resolve()
            checked += 1
            if not tgt.exists():
                problems.append(f"{rel}:{lineno}: broken link {link}")
                continue
            if anchor and tgt.suffix == ".md":
                if anchor not in anchors_of(tgt):
                    problems.append(f"{rel}:{lineno}: missing anchor {link}")

    if problems:
        print(f"check_docs: {len(problems)} broken target(s) in {checked} links:")
        for p in problems:
            print(f"  {p}")
        return 1
    print(f"check_docs: {checked} links + anchors OK across the markdown tree")
    return 0


if __name__ == "__main__":
    sys.exit(main())