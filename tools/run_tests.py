#!/usr/bin/env python3
"""One cross-platform, nonzero-on-failure entry point for controller/dashboard tests."""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile


ROOT = pathlib.Path(__file__).resolve().parents[1]


def run(label: str, command: list[str]) -> bool:
    print(f"\n== {label} ==", flush=True)
    env = os.environ.copy()
    cache = None
    if label == "compile Python":
        # Canonical skills can be mounted read-only by agent runtimes. Syntax-check them without
        # trying to create __pycache__ beside their source.
        cache = tempfile.TemporaryDirectory(prefix="determinism-lab-pycache-")
        env["PYTHONPYCACHEPREFIX"] = cache.name
    try:
        result = subprocess.run(command, cwd=ROOT, check=False, env=env)
    finally:
        if cache is not None:
            cache.cleanup()
    if result.returncode:
        print(f"FAILED ({result.returncode}): {label}", file=sys.stderr)
        return False
    return True


def controller() -> list[tuple[str, list[str]]]:
    py = sys.executable
    return [
        ("compile Python", [py, "-m", "compileall", "-q", "labctl", "dashboard/server", "tools", ".agents/skills"]),
        ("labctl unit tests", [py, "-m", "unittest", "discover", "-s", "labctl/tests", "-v"]),
        ("documentation links/references", [py, "tools/check_docs.py"]),
        ("sensitive identity scan", [py, "tools/check_sensitive.py"]),
        ("agent skill adapters", [py, "tools/sync_skills.py", "--check"]),
        ("wire declaration agreement", [py, "scripts/check_wire_agreement.py"]),
        ("engine build provenance contracts", [py, "scripts/test_engine_contracts.py"]),
    ]


def dashboard() -> list[tuple[str, list[str]]]:
    py = sys.executable
    commands = [
        (f"dashboard {path.name}", [py, str(path.relative_to(ROOT))])
        for path in sorted((ROOT / "dashboard/tests").glob("test_*.py"))
    ]
    node = shutil.which("node")
    if node:
        commands.append(("dashboard browser contract", [node, "dashboard/tests/test_experiments_ui.js"]))
    else:
        commands.append(("dashboard browser contract (Node missing)", [py, "-c", "import sys; sys.exit(1)"]))
    return commands


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", choices=("controller", "dashboard", "all"), default="all")
    args = parser.parse_args(argv)
    commands = []
    if args.group in {"controller", "all"}:
        commands.extend(controller())
    if args.group in {"dashboard", "all"}:
        commands.extend(dashboard())
    failures = [label for label, command in commands if not run(label, command)]
    if failures:
        print("\nfailed groups: " + ", ".join(failures), file=sys.stderr)
        return 1
    print(f"\nall {len(commands)} test groups passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
