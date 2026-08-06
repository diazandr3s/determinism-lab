#!/usr/bin/env python3
"""Retired and hard-deprecated legacy smoke entry point.

Use the registry-aware, preview/apply-gated labctl workflow. This file remains only so old links
fail safely instead of running an implicit multi-host mutation.
"""

from __future__ import annotations

import sys


def main() -> int:
    print(
        "scripts/smoke_test.py is disabled: it had implicit host IDs and no shared safety "
        "contract.\nPreview with: python -m labctl smoke <registered-host> --load\n"
        "Apply only after reviewing that plan: python -m labctl smoke <registered-host> "
        "--load --apply",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
