#!/usr/bin/env python3
"""All four spans of ONE finished run, from its metrics file.

The gap this fills: `transport_soak.py` reports t1-t0 only, and as a soak over hours;
`settle_profile.py` buckets one span by elapsed time. Neither answers the plain question you ask
after changing something -- "what did this run actually cost, in all four spans" -- so that answer
kept getting re-derived by hand, differently each time.

    ./span_report.py <run.bin> [--skip-seconds 10] [--label NAME]

SKIPS THE SETTLE WINDOW by default, and by the same 10 s the benchmark driver uses (bench.py's
SETTLE_SECONDS, measured -- see the note there). A run's opening seconds are first-frame CUDA and
TensorRT init, Holoviz warmup and GPU clock ramp; including them makes every configuration look
equally bad and hides the difference you were looking for.

Reads the layout from metrics_wire, never its own struct. Every script that declared its own
eventually went stale -- the v2 -> v3 bump broke three of them at once, silently, each producing
confident wrong numbers from a 56-byte stride over 64-byte records.
"""

import argparse
import pathlib
import statistics
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "dashboard" / "server"))
from metrics_wire import RECORD as REC  # noqa: E402
from metrics_wire import SOURCE_NAMES  # noqa: E402

NS_PER_MS = 1e6

# v3 record: frame_idx, t0, t1, tf, t2, ai, aux, tm
I_FRAME, I_T0, I_T1, I_TF, I_T2, I_AI, I_AUX, I_TM = range(8)

# WHICH SPAN IS WHICH, and which clocks it crosses. The last column is why photon->memory is
# quoted with a caveat on the sensor bridge and without one on the synthetic front-end: the bridge
# stamps t0 on the FPGA and t1 on the host, so that span carries however far the two clocks have
# drifted (0.36-2.6 ppm here = 30-220 ms/day). The synthetic source stamps everything on one clock,
# which is exactly what makes it the control case.
SPANS = [
    ("photon->memory", I_T0, I_T1, "sensor readout + transport into host memory"),
    ("frame prep", I_T1, I_TF, "CSI unpack + demosaic"),
    ("critical compute", I_TF, I_T2, "the application kernel"),
]


def summarize(vals):
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    q = lambda p: s[min(n - 1, int(p * (n - 1) + 0.5))]
    return {"n": n, "min": s[0], "p50": q(0.50), "p99": q(0.99), "max": s[-1],
            "std": statistics.pstdev(s) if n > 1 else 0.0}


def read_records(path):
    raw = pathlib.Path(path).read_bytes()
    usable = len(raw) // REC.size * REC.size
    if usable != len(raw):
        # A torn tail means the app was still writing, or the file was copied mid-flush. Say so:
        # silently rounding down is how a truncated run gets reported as a clean one.
        print(f"note: {len(raw) - usable} trailing byte(s) are not a whole record", file=sys.stderr)
    return [REC.unpack_from(raw, i) for i in range(0, usable, REC.size)]


def main(path, skip_seconds, label):
    recs = read_records(path)
    if not recs:
        print(f"{path}: no records")
        return 1

    # Anchor on the first VALID t1 rather than the first record: t1 is host-stamped on every path,
    # so it exists even where t0 does not (the webcam has no hardware timestamp).
    starts = [r[I_T1] for r in recs if r[I_T1] > 0]
    if not starts:
        print(f"{path}: no usable timestamps")
        return 1
    t_start = min(starts)
    cutoff = t_start + skip_seconds * 1e9
    kept = [r for r in recs if r[I_T1] >= cutoff]
    if not kept:
        print(f"{path}: every record is inside the {skip_seconds:g}s settle window "
              f"({len(recs)} records, {(max(starts) - t_start) / 1e9:.1f}s long)")
        return 1

    span_s = (max(r[I_T1] for r in kept) - min(r[I_T1] for r in kept)) / 1e9
    name = label or pathlib.Path(path).name
    print(f"\n{name}")
    print(f"  {len(kept)} records over {span_s:.1f}s "
          f"({len(recs) - len(kept)} discarded as settle), "
          f"{len(kept) / span_s if span_s else 0:.1f} fps")

    # Frames the pipeline never delivered, inside the kept window only -- so it describes this
    # configuration rather than including the drops every pipeline takes while starting.
    idx = [r[I_FRAME] for r in kept]
    gaps = sum(max(0, b - a - 1) for a, b in zip(idx, idx[1:]))
    if gaps:
        print(f"  {gaps} dropped frame(s)")

    print(f"  {'span':<18s} {'n':>6s} {'p50':>8s} {'p99':>8s} {'max':>9s} {'std':>8s}")
    rows = list(SPANS)
    for nm, a, b, _why in rows:
        vals = [(r[b] - r[a]) / NS_PER_MS for r in kept if r[a] > 0 and r[b] > 0 and r[b] >= r[a]]
        st = summarize(vals)
        if not st:
            # n/a and 0 are different facts: this path does not produce the span at all.
            print(f"  {nm:<18s} {'n/a':>6s}")
            continue
        print(f"  {nm:<18s} {st['n']:>6d} {st['p50']:>8.3f} {st['p99']:>8.3f} "
              f"{st['max']:>9.3f} {st['std']:>8.3f}")

    # The AI branch is a duration already, not a pair of stamps, and it is absent when the
    # antagonist is off -- which is a configuration, not a fault.
    ai = [r[I_AI] / NS_PER_MS for r in kept if r[I_AI] > 0]
    st = summarize(ai)
    if st:
        print(f"  {'ai workload':<18s} {st['n']:>6d} {st['p50']:>8.3f} {st['p99']:>8.3f} "
              f"{st['max']:>9.3f} {st['std']:>8.3f}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--skip-seconds", type=float, default=10.0,
                    help="discard this much from the start (default 10, matching bench.py)")
    ap.add_argument("--label", default="", help="name to print instead of the filename")
    a = ap.parse_args()
    sys.exit(main(a.run, a.skip_seconds, a.label))
