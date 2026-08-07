#!/usr/bin/env python3
"""Validate a closed instrumentation plan against immutable source bytes."""

from __future__ import annotations

import pathlib
import sys


REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPOSITORY_ROOT))

from labctl.instrumentation_plan import validate_main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(validate_main())
