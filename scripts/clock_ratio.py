#!/usr/bin/env python3
"""Measure the FPGA clock against the host clock, using data we already record.

The question this answers: is photon→memory (t1−t0) growing because the bridge is genuinely
delivering frames later, or because the two CLOCKS are running at slightly different speeds?

Those look identical if you only ever look at t1−t0. They are trivially separable if you look at
frame INTERVALS instead, and that needs no new instrumentation at all:

    the camera emits frames at a fixed rate. Between two frames the FPGA clock advances by some
    Δt0 and the host clock by some Δt1. If both clocks tick at the same rate then Δt1/Δt0 = 1
    exactly, however large t1−t0 happens to be. If the host clock runs fast by 1 part per million,
    the ratio is 1.000001 — and t1−t0 grows by 1 µs every second, 3.6 ms every hour, 86 ms a day,
    with nothing whatsoever wrong with the bridge.

So the ratio separates a real delivery delay (ratio = 1, offset large) from clock drift
(ratio ≠ 1, offset growing linearly). A crystal that is 1.3 ppm off — utterly ordinary, well inside
a typical ±20 ppm part — produces ~110 ms of apparent latency per day.

Uses the whole run as one long baseline rather than averaging per-frame deltas, because a frequency
ratio is best measured over the longest interval available: endpoint noise divides away.
"""

import struct
import sys

REC = struct.Struct("<Qqqqqq Q")   # frame, t0, t1, tf, t2, ai, aux -- mirrors metrics_wire.hpp


def main(path):
    raw = open(path, "rb").read()
    n = len(raw) // REC.size
    recs = [REC.unpack_from(raw, i * REC.size) for i in range(n)]
    # Bridge-stamped frames only; the webcam path has no t0.
    recs = [r for r in recs if r[1] > 0 and r[2] > 0]
    if len(recs) < 100:
        print(f"{path}: only {len(recs)} bridge-stamped records — need a longer run")
        return 1

    first, last = recs[0], recs[-1]
    span_fpga = last[1] - first[1]     # Δ across the run in the FPGA's clock
    span_host = last[2] - first[2]     # Δ across the run in the host's clock
    if span_fpga <= 0:
        print("FPGA timestamps do not advance; cannot measure")
        return 1

    ratio = span_host / span_fpga
    ppm = (ratio - 1.0) * 1e6
    hours = span_fpga / 1e9 / 3600
    drift_total_ms = (span_host - span_fpga) / 1e6

    off_first = (first[2] - first[1]) / 1e6
    off_last = (last[2] - last[1]) / 1e6

    print(f"file            : {path}")
    print(f"frames          : {len(recs)}   elapsed {hours*60:.1f} min")
    print(f"host/FPGA ratio : {ratio:.9f}   ({ppm:+.3f} ppm)")
    print(f"t1-t0 at start  : {off_first:.3f} ms")
    print(f"t1-t0 at end    : {off_last:.3f} ms")
    print(f"change over run : {off_last - off_first:+.3f} ms "
          f"(clock drift alone predicts {drift_total_ms:+.3f} ms)")
    print()
    if abs(ppm) < 0.05:
        print("VERDICT: the clocks track each other. Any change in t1-t0 is NOT drift —")
        print("         it is the bridge genuinely delivering later.")
    else:
        print(f"VERDICT: the clocks are running at different rates ({ppm:+.3f} ppm).")
        print(f"         That alone adds {ppm * 3.6:+.2f} ms of apparent latency per hour,")
        print(f"         {ppm * 86.4:+.1f} ms per day, with the bridge behaving perfectly.")
        print("         t1-t0 cannot be read as photon->memory until this is disciplined.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "run.bin"))
