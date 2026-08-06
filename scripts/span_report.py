#!/usr/bin/env python3
"""Qualified host path and diagnostic spans from one finished critical-run artifact.

The gap this fills: `transport_soak.py` reports t1-t0 only, and as a soak over hours;
`settle_profile.py` buckets metrics by elapsed time. Neither answers the plain question you ask
after changing something -- "what did this run actually cost across the host path" -- so that answer
kept getting re-derived by hand, differently each time.

    ./span_report.py <run.bin> [--sidecar run.json] [--skip-seconds 10] [--label NAME]

SKIPS THE SETTLE WINDOW by default, and by the same 10 s the benchmark driver uses (bench.py's
SETTLE_SECONDS, measured -- see the note there). A run's opening seconds are first-frame CUDA and
TensorRT init, Holoviz warmup and GPU clock ramp; including them makes every configuration look
equally bad and hides the difference you were looking for.

Reads the layout from metrics_wire, never its own struct. Every script that declared its own
eventually went stale -- the v2 -> v3 bump broke three of them at once, silently, each producing
confident wrong numbers from a 56-byte stride over 64-byte records.
"""

import argparse
import math
import pathlib
import statistics
import sys
from run_artifact import ArtifactError, load_sidecar, read_critical_records

NS_PER_MS = 1e6

# Current record: frame_idx, t0, t1, tf, t2, ai, aux, tm
I_FRAME, I_T0, I_T1, I_TF, I_T2, I_AI, I_AUX, I_TM = range(8)

# WHICH SPAN IS WHICH, and which clocks it crosses. Source->memory is experimental on HSB and a
# same-anchor duration on synthetic: the bridge
# stamps t0 on the FPGA and t1 on the host, so that span carries however far the two clocks have
# drifted (0.36-2.6 ppm here = 30-220 ms/day). The synthetic source stamps everything on one clock,
# which is exactly what makes it the control case.
def summarize(vals):
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    q = lambda p: s[min(n - 1, max(0, math.ceil(p * n) - 1))]
    return {"n": n, "min": s[0], "p50": q(0.50), "p99": q(0.99), "max": s[-1],
            "std": statistics.pstdev(s) if n > 1 else 0.0}


def main(path, skip_seconds, label, sidecar_path=None):
    try:
        sidecar = load_sidecar(path, sidecar_path)
        recs = read_critical_records(path)
    except ArtifactError as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return 1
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

    source = sidecar["effective_source"]
    rows = []
    if source == "hsb":
        # Cross-clock observations may legitimately be negative. Preserve the sign rather than
        # hiding precisely the records that expose clock/event-semantic problems.
        rows.append(("source->memory [experimental]", I_T0, I_T1, True))
        rows.append(("sensor readout [comparison]", I_T0, I_TM, False))
    elif source == "sim":
        rows.append(("source->memory [comparison]", I_T0, I_T1, False))
    host_status = "comparison candidate" if sidecar["result_sync"] else "invalid: unsynchronized"
    rows.extend([
        (f"critical host path [{host_status}]", I_T1, I_T2, False),
        ("receiver->enqueue [experimental]", I_T1, I_TF, False),
        ("enqueue->result [experimental]", I_TF, I_T2, False),
    ])
    if not sidecar["result_sync"]:
        rows = [(f"{name.split(' [', 1)[0]} [invalid: unsynchronized]", a, b, signed)
                for name, a, b, signed in rows]
    print(f"  source={source} topology={sidecar['topology']} result_sync={sidecar['result_sync']}")
    print(f"  {'span':<37s} {'n':>6s} {'p50':>8s} {'p99':>8s} {'max':>9s} {'std':>8s}")
    for nm, a, b, signed in rows:
        vals = [(r[b] - r[a]) / NS_PER_MS for r in kept
                if r[a] > 0 and r[b] > 0 and (signed or r[b] >= r[a])]
        st = summarize(vals)
        if not st:
            # n/a and 0 are different facts: this path does not produce the span at all.
            print(f"  {nm:<37s} {'n/a':>6s}")
            continue
        print(f"  {nm:<37s} {st['n']:>6d} {st['p50']:>8.3f} {st['p99']:>8.3f} "
              f"{st['max']:>9.3f} {st['std']:>8.3f}")

    if not sidecar["result_sync"]:
        print("  INVALID FOR COMPARISON: result_sync=false changes the execution contract; "
              "every reported span and the complete row are invalid.")
    print("  note: labels above are metric-level interpretation only. Device readiness, clocks, "
          "sample count, activation and immutable provenance still require a verified result bundle.")
    print("  note: AI is intentionally absent here: its fixed role file cannot be bound to this "
          "finished run without the benchmark driver's capture/provenance checks.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--sidecar", help="sidecar path (default: adjacent .json with matching run_id)")
    ap.add_argument("--skip-seconds", type=float, default=10.0,
                    help="discard this much from the start (default 10, matching bench.py)")
    ap.add_argument("--label", default="", help="name to print instead of the filename")
    a = ap.parse_args()
    raise SystemExit(main(a.run, a.skip_seconds, a.label, a.sidecar))
