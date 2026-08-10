#!/usr/bin/env python3
"""Run the bounded read-only application inventory from a repository checkout."""

from __future__ import annotations

import pathlib
import sys


REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPOSITORY_ROOT))

from labctl.instrumentation_plan import inventory_main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(inventory_main())
