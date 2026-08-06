#!/usr/bin/env python3
"""Generate the browser's offline catalog snapshot from the canonical JSON catalog."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "catalog" / "catalog.json"
TARGET = ROOT / "dashboard" / "web" / "js" / "catalog.generated.js"
SERVER_DIR = ROOT / "dashboard" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from descriptor_catalog import validate_catalog  # noqa: E402


def render() -> str:
    catalog = validate_catalog(json.loads(SOURCE.read_text(encoding="utf-8")))
    payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return (
        "/* Generated from catalog/catalog.json; do not edit by hand. */\n"
        f"globalThis.DETERMINISM_CATALOG = Object.freeze({payload});\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="fail if the generated file is stale")
    args = parser.parse_args()
    expected = render()
    if args.check:
        actual = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if actual != expected:
            print(f"stale generated catalog: {TARGET.relative_to(ROOT)}", file=sys.stderr)
            return 1
        print("catalog snapshot is current")
        return 0
    TARGET.write_text(expected, encoding="utf-8")
    print(f"wrote {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
