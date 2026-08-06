#!/usr/bin/env python3
"""Generate minimal Claude discovery adapters from canonical agent-neutral skills."""

from __future__ import annotations

import argparse
import pathlib
import re
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "agent/skills"
ADAPTERS = ROOT / ".claude/skills"
ADAPTER_README = ADAPTERS / "README.md"
ADAPTER_README_TEXT = """# Claude skill adapters

These files are generated discovery adapters. Canonical procedures live in `agent/skills/`.
Use `py -3.14 agent/sync_skills.py --check` (or another supported 3.11–3.14 launcher) on
Windows, or `python3 agent/sync_skills.py --check` on macOS/Linux, to detect drift.
"""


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


def stale_generated_adapters(wanted: dict[pathlib.Path, str]) -> list[pathlib.Path]:
    """Return stale adapters that unmistakably carry this generator's ownership marker.

    Unknown directories and extra files may be a colleague's personal/project skills. They are
    outside this repository generator's authority and are deliberately ignored and preserved.
    """
    stale: list[pathlib.Path] = []
    if not ADAPTERS.is_dir():
        return stale
    for skill_file in ADAPTERS.glob("*/SKILL.md"):
        if skill_file in wanted:
            continue
        try:
            body = skill_file.read_text(encoding="utf-8")
        except OSError:
            continue
        if ("# Canonical skill adapter" in body
                and "CANONICAL_SKILL: `agent/skills/" in body):
            stale.append(skill_file)
    return sorted(stale)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument(
        "--prune", action="store_true",
        help="remove only stale files carrying this generator's ownership marker",
    )
    args = parser.parse_args(argv)
    wanted = expected()
    stale = stale_generated_adapters(wanted)
    mismatched = [path for path, text in wanted.items()
                  if not path.is_file() or path.read_text(encoding="utf-8") != text]
    readme_mismatch = (not ADAPTER_README.is_file()
                       or ADAPTER_README.read_text(encoding="utf-8") != ADAPTER_README_TEXT)
    if args.check:
        for path in stale:
            print(f"stale adapter: {path.relative_to(ROOT)}", file=sys.stderr)
        for path in mismatched:
            print(f"out-of-date adapter: {path.relative_to(ROOT)}", file=sys.stderr)
        if readme_mismatch:
            print(f"out-of-date adapter README: {ADAPTER_README.relative_to(ROOT)}",
                  file=sys.stderr)
        return 1 if stale or mismatched or readme_mismatch else 0
    if args.prune:
        for path in stale:
            path.unlink()
            try:
                path.parent.rmdir()  # succeeds only when no colleague-owned content is present
            except OSError:
                pass
    for path, text in wanted.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(path.relative_to(ROOT))
    ADAPTERS.mkdir(parents=True, exist_ok=True)
    ADAPTER_README.write_text(ADAPTER_README_TEXT, encoding="utf-8")
    print(ADAPTER_README.relative_to(ROOT))
    if stale and not args.prune:
        print("stale generated adapters were preserved; pass --prune to remove them",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
