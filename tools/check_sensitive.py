#!/usr/bin/env python3
"""Fail if first-party tracked/candidate files contain device identity shaped evidence."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
SELF = pathlib.Path(__file__).resolve()
PATTERNS = (
    ("device serial", re.compile(
        r"(?i)\bserial(?:_number)?[\"'` :_=]{1,12}[0-9a-f]{12,}\b")),
    ("partial GPU UUID", re.compile(r"\bGPU-[0-9a-fA-F]{8}-\.\.\.")),
    ("known private alias", re.compile(r"\bspark-648b\b")),
)


def candidate_files() -> list[pathlib.Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT, check=True, capture_output=True,
    )
    paths = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = ROOT / raw.decode("utf-8")
        if path == SELF or "external" in path.relative_to(ROOT).parts or not path.is_file():
            continue
        paths.append(path)
    return paths


def main() -> int:
    findings = []
    for path in candidate_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            for label, pattern in PATTERNS:
                if pattern.search(line):
                    findings.append(
                        f"{path.relative_to(ROOT)}:{line_number}: {label} must be redacted"
                    )
    if findings:
        print("\n".join(findings), file=sys.stderr)
        return 1
    print("no first-party device serials, partial GPU UUIDs, or known private aliases found")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
