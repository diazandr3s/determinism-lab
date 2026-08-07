#!/usr/bin/env python3
"""Tiny executable fixture for the generic instrumented-application runner."""

from __future__ import annotations

import os
import pathlib
import sys


ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from labctl.host_span import Reason, Recorder  # noqa: E402


def main() -> int:
    output = os.environ["DETERMINISM_LAB_HOST_SPAN_PATH"]
    maximum = int(os.environ["DETERMINISM_LAB_HOST_SPAN_MAX_RECORDS"])
    sample_start = int(os.environ["DETERMINISM_LAB_SAMPLE_START"])
    sample_count = int(os.environ["DETERMINISM_LAB_EXPECTED_SAMPLES"])
    spans = [int(item.split("=", 1)[1])
             for item in os.environ["DETERMINISM_LAB_HOST_SPAN_IDS"].split(",")]
    mode = sys.argv[1] if len(sys.argv) > 1 else "valid"
    if mode == "cwd" and pathlib.Path.cwd().resolve() != pathlib.Path(sys.argv[2]).resolve():
        print("instrumented runner did not select the requested workspace", file=sys.stderr)
        return 4
    if mode == "noisy":
        print("S" * (96 * 1024), flush=True)
        print("E" * (96 * 1024), file=sys.stderr, flush=True)
    with Recorder(output, maximum) as recorder:
        for sample_id in range(sample_start, sample_start + sample_count):
            for span_id in spans:
                if mode == "invalid" and sample_id == sample_start and span_id == spans[0]:
                    recorder.record_invalid(sample_id, span_id, Reason.ENDPOINT_INVALID)
                elif mode == "dropped" and sample_id == sample_start and span_id == spans[0]:
                    recorder.record_dropped(sample_id, span_id, Reason.UPSTREAM_DROP)
                else:
                    start = 1_000_000 + sample_id * 1_000 + span_id
                    recorder.record(sample_id, span_id, start, start + 250)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
