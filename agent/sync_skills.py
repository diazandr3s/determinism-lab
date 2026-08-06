#!/usr/bin/env python3
"""Generate minimal Claude discovery adapters from canonical agent-neutral skills."""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "agent/skills"
ADAPTERS = ROOT / ".claude/skills"


def metadata(path: pathlib.Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"---\nname:\s*([^\n]+)\ndescription:\s*([^\n]+)\n---\n", text)
    if not match:
        raise ValueError(f"{path} needs name and one-line description frontmatter")
    return match.group(1).strip(), match.group(2).strip()


def adapter_text(name: str, description: str) -> str:
    return f"""---
name: {name}
description: {description}
---

# Canonical skill adapter

CANONICAL_SKILL: `agent/skills/{name}/SKILL.md`

Read the canonical skill completely and follow it. This adapter intentionally contains no
procedure; keeping procedure in one file prevents agent-specific onboarding drift.
"""


def expected() -> dict[pathlib.Path, str]:
    result = {}
    for skill in sorted(CANONICAL.glob("*/SKILL.md")):
        name, description = metadata(skill)
        if name != skill.parent.name:
            raise ValueError(f"{skill}: name must equal directory {skill.parent.name!r}")
        result[ADAPTERS / name / "SKILL.md"] = adapter_text(name, description)
    return result


def unexpected_paths(wanted: dict[pathlib.Path, str]) -> list[pathlib.Path]:
    """Anything below a generated adapter directory except its one SKILL.md is drift."""
    allowed_dirs = {path.parent for path in wanted}
    unexpected: list[pathlib.Path] = []
    if not ADAPTERS.is_dir():
        return unexpected
    for child in ADAPTERS.iterdir():
        if child.is_dir() and child not in allowed_dirs:
            unexpected.append(child)
    for directory in allowed_dirs:
        if not directory.is_dir():
            continue
        unexpected.extend(path for path in directory.iterdir() if path.name != "SKILL.md")
    return sorted(unexpected)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    wanted = expected()
    existing = set(ADAPTERS.glob("*/SKILL.md"))
    stale = sorted(existing - set(wanted))
    extras = unexpected_paths(wanted)
    mismatched = [path for path, text in wanted.items()
                  if not path.is_file() or path.read_text(encoding="utf-8") != text]
    if args.check:
        for path in stale:
            print(f"stale adapter: {path.relative_to(ROOT)}", file=sys.stderr)
        for path in mismatched:
            print(f"out-of-date adapter: {path.relative_to(ROOT)}", file=sys.stderr)
        for path in extras:
            print(f"unexpected adapter content: {path.relative_to(ROOT)}", file=sys.stderr)
        return 1 if stale or mismatched or extras else 0
    for path in sorted(extras, reverse=True):
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    for path in stale:
        path.unlink()
    for path, text in wanted.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(path.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
