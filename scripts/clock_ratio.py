#!/usr/bin/env python3
"""Measure the relative rate of HSB frame stamps and host receiver observations.

This tool reports how the cross-clock ``t1-t0`` observation changes over one finished HSB run.
It does *not* identify a physical delivery latency or, by itself, distinguish oscillator drift
from a linearly moving receiver/queue event.  Pair it with the run's PTP monitor evidence and a
physical-response probe when investigating a trend.

The adjacent run sidecar is mandatory: record bytes alone do not say which source, clocks, and
events produced t0 and t1.
"""

from __future__ import annotations

import sys

from run_artifact import ArtifactError, load_sidecar, read_critical_records


def main(path: str) -> int:
    try:
        sidecar = load_sidecar(path)
        if sidecar["effective_source"] != "hsb":
            raise ArtifactError(
                f"clock-ratio observation requires HSB evidence, got "
                f"{sidecar['effective_source']!r}"
            )
        recs = read_critical_records(path)
        if any(record[1] <= 0 for record in recs):
            raise ArtifactError("HSB run contains a record without an FPGA frame timestamp")
    except ArtifactError as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return 1

    if len(recs) < 100:
        print(f"{path}: only {len(recs)} HSB records — need at least 100", file=sys.stderr)
        return 1

    first, last = recs[0], recs[-1]
    span_fpga = last[1] - first[1]
    span_host = last[2] - first[2]
    if span_fpga <= 0 or span_host <= 0:
        print("FPGA/host timestamps do not advance across the run", file=sys.stderr)
        return 1

    ratio = span_host / span_fpga
    ppm = (ratio - 1.0) * 1e6
    minutes = span_fpga / 1e9 / 60
    rate_component_ms = (span_host - span_fpga) / 1e6
    off_first = (first[2] - first[1]) / 1e6
    off_last = (last[2] - last[1]) / 1e6

    print(f"file                    : {path}")
    print(f"source/topology         : hsb/{sidecar['topology']}")
    print(f"frames                  : {len(recs)}   elapsed {minutes:.1f} min")
    print(f"host/FPGA interval ratio: {ratio:.9f}   ({ppm:+.3f} ppm)")
    print(f"t1-t0 observation start : {off_first:.3f} ms")
    print(f"t1-t0 observation end   : {off_last:.3f} ms")
    print(f"observed change         : {off_last - off_first:+.3f} ms")
    print(f"interval-rate component : {rate_component_ms:+.3f} ms")
    print()
    if abs(ppm) < 0.05:
        print("OBSERVATION: no material relative-rate trend was resolved in this run.")
    else:
        print(
            f"OBSERVATION: the t1/t0 intervals differ by {ppm:+.3f} ppm "
            f"({ppm * 3.6:+.2f} ms/hour)."
        )
    print("INTERPRETATION: t1-t0 crosses FPGA and host clocks and t1 is a post-receiver")
    print("observation. The rate can contain clock offset/rate, receiver-event movement, or")
    print("delivery/queue movement. It is not physical latency and does not name a cause alone.")
    print("Correlate with --ptp-monitor via ptp_vs_latency.py and, where available, the")
    print("gain-step physical-response bound from probe_latency.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "run.bin"))
