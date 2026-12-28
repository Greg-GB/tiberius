#!/usr/bin/env python3
"""bump_version: sync the release version across every version-bearing file.

Single source of truth is pyproject.toml. The script reads the current
version from there, verifies that ALL version-bearing files agree with it,
and rewrites them to the new version in one pass.

Usage:
    python3 scripts/bump_version.py            # show the current version
    python3 scripts/bump_version.py --check    # verify every file agrees (CI runs this)
    python3 scripts/bump_version.py 0.9.0      # bump every file to 0.9.0

Files synced (nine):
    pyproject.toml          version = "X.Y.Z"
    plugin.yaml             version: X.Y.Z
    package.json            "version" (root pi package manifest)
    opencode/package.json   "version"
    pi/package.json         "version"
    opencode/package-lock.json / pi/package-lock.json
                            the top-level "version" and the packages."."
                            entry — never a dependency entry (those sit
                            deeper in the indent, e.g. iconv-lite)
    README.md               the pi install pin
                            (git:github.com/Greg-GB/tiberius@vX.Y.Z)
    docs/pi.md              the pi install pin (same form)

The script refuses to run when the files are not already in sync with
pyproject.toml (drift is the bug this exists to prevent), and re-verifies
every file after writing. It never commits — the diff is for the release PR.
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")

# (relative path, kind) — kind drives how the current version is located and replaced.
FILES = [
    ("pyproject.toml", "toml"),
    ("plugin.yaml", "yaml"),
    ("package.json", "json"),
    ("opencode/package.json", "json"),
    ("pi/package.json", "json"),
    ("opencode/package-lock.json", "lockfile"),
    ("pi/package-lock.json", "lockfile"),
    ("README.md", "readmepin"),
    ("docs/pi.md", "readmepin"),
]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def current_version() -> str:
    m = re.search(r'^version = "(\d+\.\d+\.\d+)"', read("pyproject.toml"), re.MULTILINE)
    if not m:
        sys.exit("cannot find version = \"X.Y.Z\" in pyproject.toml")
    return m.group(1)


def file_version(rel: str, kind: str, expect: str) -> str | None:
    """The version a file currently carries (matched against `expect`), or None."""
    text = read(rel)
    if kind == "toml":
        return expect if re.search(r'^version = "%s"' % re.escape(expect), text, re.MULTILINE) else None
    if kind == "yaml":
        return expect if re.search(r"^version: %s$" % re.escape(expect), text, re.MULTILINE) else None
    if kind == "json":
        try:
            return expect if json.loads(text).get("version") == expect else None
        except json.JSONDecodeError:
            return None
    if kind == "lockfile":
        # Two spots, both anchored to exact indent: top-level (2 spaces) and
        # packages."." (6 spaces). Dependency entries sit at 8+ spaces and
        # can never match.
        top = re.search(r'^  "version": "([^"]+)",', text, re.MULTILINE)
        dot = re.search(r'^      "version": "([^"]+)",', text, re.MULTILINE)
        if top and dot and top.group(1) == expect and dot.group(1) == expect:
            return expect
        return None
    if kind == "readmepin":
        m = re.search(r"git:github\.com/Greg-GB/tiberius@v([^\s`)\]]+)", text)
        if m and m.group(1) == expect:
            return expect
        return None
    return None


def write_version(rel: str, kind: str, old: str, new: str) -> None:
    text = read(rel)
    if kind == "toml":
        text = re.sub(r'^version = "%s"' % re.escape(old), f'version = "{new}"', text, count=1, flags=re.MULTILINE)
    elif kind == "yaml":
        text = re.sub(r"^version: %s$" % re.escape(old), f"version: {new}", text, count=1, flags=re.MULTILINE)
    elif kind == "json":
        text = re.sub(r'"version": "%s"' % re.escape(old), f'"version": "{new}"', text, count=1)
    elif kind == "lockfile":
        text = re.sub(r'^  "version": "%s",' % re.escape(old), f'  "version": "{new}",', text, count=1, flags=re.MULTILINE)
        text = re.sub(r'^      "version": "%s",' % re.escape(old), f'      "version": "{new}",', text, count=1, flags=re.MULTILINE)
    elif kind == "readmepin":
        text = re.sub(
            r"git:github\.com/Greg-GB/tiberius@v%s" % re.escape(old),
            f"git:github.com/Greg-GB/tiberius@v{new}",
            text, count=1)
    (ROOT / rel).write_text(text, encoding="utf-8")


def check() -> int:
    """Verify-only mode (what CI runs): every file must carry the pyproject version.

    Reuses the same FILES list and file_version() probes as the bump path, so
    the check can never drift from what the script writes. Exit 1 on any
    disagreement, naming the files.
    """
    cur = current_version()
    drift = [rel for rel, kind in FILES if file_version(rel, kind, cur) is None]
    if drift:
        print(f"version drift: {len(drift)} file(s) are not at {cur}:")
        for rel in drift:
            print(f"  - {rel}")
        return 1
    print(f"all {len(FILES)} version-bearing files agree: {cur}")
    return 0


def main() -> int:
    if len(sys.argv) == 2 and sys.argv[1] == "--check":
        return check()
    cur = current_version()
    if len(sys.argv) != 2:
        print(f"current version: {cur}")
        print("usage: bump_version.py X.Y.Z")
        return 0
    new = sys.argv[1]
    if not SEMVER.match(new):
        sys.exit(f"not a semver X.Y.Z: {new!r}")
    if new == cur:
        print(f"already at {cur}; nothing to do")
        return 0

    # Precondition: every file agrees with pyproject.toml.
    drift = [rel for rel, kind in FILES if file_version(rel, kind, cur) is None]
    if drift:
        print(f"abort: these files are not at {cur} (expected in sync with pyproject.toml):")
        for rel in drift:
            print(f"  - {rel}")
        return 1

    for rel, kind in FILES:
        write_version(rel, kind, cur, new)

    # Postcondition: re-read everything.
    drift = [rel for rel, kind in FILES if file_version(rel, kind, new) is None]
    if drift:
        print(f"abort: post-write verification failed for: {drift}")
        return 1
    for rel, kind in FILES:
        if kind == "lockfile":
            json.loads(read(rel))  # must still parse
        if kind == "readmepin":
            assert f"tiberius@v{new}" in read(rel)  # pin survived the rewrite
    print(f"bumped {cur} -> {new} across {len(FILES)} files; review `git diff` and commit for the release PR")
    return 0


if __name__ == "__main__":
    sys.exit(main())
