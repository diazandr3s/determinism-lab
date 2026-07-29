#!/usr/bin/env python3
"""
How long does a run take to reach steady state?

Every benchmark capture has to throw away the beginning of a run, because the first seconds are
not representative: CUDA and TensorRT initialise, Holoviz warms up, and -- the effect that
actually dominates -- the GPU clocks ramp under sustained load. Discard too little and you fold
warmup into the result; discard too much and you pay for it on every experiment in a sweep.

The dashboard has long used 3 s, on the reasoning that steady state arrives within ~1 s. That is
plausible for CUDA/TensorRT init and almost certainly wrong for clock ramp, which settles over
tens of seconds. Rather than argue about it, this measures it: bucket a long run by elapsed time
and watch each span's median until it stops moving.

Usage:
    ./settle_profile.py <ssh-alias> [--bucket 10] [--stable-pct 2] [--stable-buckets 3]

Reads the newest run file on that host, so start a representative run first -- ideally the
configuration you actually benchmark, since a lightly-loaded pipeline settles faster than a
loaded one and would give you a reassuring but useless answer.
"""

import argparse
import base64
import pathlib
import subprocess
import sys
from statistics import median

# Import the ONE definition of the record layout rather than mirroring it.
#
# This block used to declare a 56-byte v2 record -- and RECORD_SIZE = 56 as a literal, so even
# the length could not track the struct. (The `.replace("q", "q")` it carried was a no-op, which
# is its own small warning about how much attention this line was getting.) The wire has been v3
# and 64 bytes for some time; a stale stride returns plausible nonsense rather than an error.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "dashboard" / "server"))
from metrics_wire import RECORD, RECORD_SIZE  # noqa: E402

SPANS = ("transport", "prep", "compute", "ai")


def fetch(alias):
    """Pull the whole newest run file. base64 so binary survives the ssh pipe."""
    cmd = ("F=$(ls -t ~/determinism-lab/results/run_*.bin | head -1); "
           "echo $F >&2; base64 < $F")
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", alias, cmd],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        sys.exit(f"could not read a run file from {alias}: {p.stderr.strip()}")
    print(f"run file: {p.stderr.strip()}")
    return base64.b64decode(p.stdout)


def parse(blob):
    """-> list of (elapsed_seconds, {span: ms}) in arrival order."""
    out = []
    t0_ref = None
    for i in range(len(blob) // RECORD_SIZE):
        _, t0, t1, tf, t2, ai, _aux, _tm = RECORD.unpack_from(blob, i * RECORD_SIZE)
        if t1 <= 0:
            continue
        if t0_ref is None:
            t0_ref = t1
        spans = {}
        # Only record a span when its endpoints are actually stamped; a zero means "this
        # platform or configuration does not produce it", which is different from zero latency.
        if t0 > 0 and t1 > t0:
            spans["transport"] = (t1 - t0) / 1e6
        if tf > 0 and tf > t1:
            spans["prep"] = (tf - t1) / 1e6
        if t2 > 0 and tf > 0 and t2 > tf:
            spans["compute"] = (t2 - tf) / 1e6
        if ai > 0:
            spans["ai"] = ai / 1e6
        out.append(((t1 - t0_ref) / 1e9, spans))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("alias", help="ssh alias of the host to profile")
    ap.add_argument("--bucket", type=float, default=10.0, help="bucket width, seconds")
    ap.add_argument("--mads", type=float, default=3.0,
                    help="settled once a bucket median is within this many MADs of steady state")
    args = ap.parse_args()

    samples = parse(fetch(args.alias))
    if not samples:
        sys.exit("no usable records")
    duration = samples[-1][0]
    print(f"{len(samples)} records over {duration:.0f} s "
          f"({len(samples)/max(duration,1):.0f} fps)\n")

    # Bucket by elapsed time and take each span's median per bucket.
    nb = int(duration // args.bucket) + 1
    buckets = [{s: [] for s in SPANS} for _ in range(nb)]
    for elapsed, spans in samples:
        b = min(int(elapsed // args.bucket), nb - 1)
        for s, v in spans.items():
            buckets[b][s].append(v)

    present = [s for s in SPANS if any(buckets[b][s] for b in range(nb))]
    med = {s: [median(buckets[b][s]) if buckets[b][s] else None for b in range(nb)]
           for s in present}

    hdr = "  t (s) │ " + " │ ".join(f"{s:>10}" for s in present)
    print(hdr)
    print("─" * len(hdr))
    for b in range(nb):
        row = f"{b*args.bucket:5.0f}+ │ "
        row += " │ ".join(
            (f"{med[s][b]:10.2f}" if med[s][b] is not None else " " * 10) for s in present)
        print(row)

    # Settle point per span: the first bucket from which EVERY later bucket is indistinguishable
    # from steady state.
    #
    # "Indistinguishable" has to be judged against the signal's own noise, not a fixed
    # percentage. An earlier version of this used a 2% tolerance and reported a 200 s settle on
    # data that was visibly stationary from the start -- with ~5% bucket-to-bucket variation, a
    # 2% window is simply a random wait until three buckets happen to land close together. It was
    # measuring noise and calling it drift.
    #
    # So: take the back half as steady state, and use its median absolute deviation as the yard
    # stick. A bucket counts as settled when it sits within --mads MADs of the steady median.
    # Requiring every LATER bucket to qualify (rather than a short run) is what distinguishes a
    # genuine warmup transient from a lucky streak.
    print()
    worst = 0.0
    for s in present:
        vals = [v for v in med[s] if v is not None]
        if len(vals) < 6:
            print(f"{s:>10}: too few buckets to judge")
            continue
        tail = vals[len(vals) // 2:]
        steady = median(tail)
        mad = median([abs(v - steady) for v in tail]) or (abs(steady) * 0.01)
        tol = args.mads * mad

        # Show the opening buckets as multiples of the steady-state spread, and let a human read
        # where the transient ends. Deliberately NOT an automatic settle point: three attempts at
        # thresholding this produced answers between 2 s and 750 s on the same stationary data,
        # because a threshold search over data with no transient just latches onto whichever
        # bucket happened to fall outside. The table is the evidence; a number invented from it
        # would only look more authoritative than it is.
        sigmas = []
        for b in range(min(8, nb)):
            v = med[s][b]
            sigmas.append("   n/a" if v is None else f"{(v - steady) / mad:+5.1f}s")
        print(f"{s:>10}: steady {steady:.2f} ms (MAD {mad:.3f})   "
              f"opening buckets: {' '.join(sigmas)}")
        # Anything beyond a few MADs in bucket 0 that is gone by bucket 1-2 is warmup.
        if abs(vals[0] - steady) > args.mads * mad:
            b1 = next((b for b in range(1, nb)
                       if med[s][b] is not None and abs(med[s][b] - steady) <= args.mads * mad),
                      None)
            if b1 is not None:
                worst = max(worst, b1 * args.bucket)

    print(f"\nWarmup transient clears by ~{worst:.0f} s in this run "
          f"(bucket width {args.bucket:.0f} s, so that is the resolution of this answer).")
    print("Read the opening buckets above rather than trusting that number alone: a value inside")
    print("+/-3 MADs is indistinguishable from steady state, so only a clearly larger first")
    print("bucket is warmup. Re-measure on a configuration that runs NEAR OR OVER budget before")
    print("standardising -- a pipeline that is queueing takes longer to reach steady depth than")
    print("one with headroom, and that is the case a discard window has to cover.")


if __name__ == "__main__":
    main()
