#!/usr/bin/env python3
"""Track photon→memory (t1−t0) over hours or days, to characterise the sensor bridge's latency creep.

The bridge accumulates delivery latency slowly: after days of uptime it reached ~330 ms, and a
power cycle returned it to ~10 ms. That is a rate, and a rate cannot be read off two points taken a
day apart — you need the curve. This samples it.

Deliberately passive. It reads the metrics file the running app is already writing and computes the
span itself; it never restarts anything, because a restart is one of the things under test and
would destroy the measurement it was meant to inform.

Each sample records the full distribution, not just a median, because the two candidate mechanisms
look different in the spread: a steadily growing queue moves p50 and p99 together and keeps std
small, whereas intermittent stalls move p99 and max while leaving p50 alone.

    ./transport_soak.py <host> <host_id> [--interval 300] [--samples 600] [--out FILE]

Leave it running. Ctrl-C is safe; the CSV is flushed every sample.
"""

import argparse
import csv
import pathlib
import statistics
import subprocess
import sys
import time

# Import the ONE definition of the record layout rather than restating it.
#
# This line used to read struct.Struct("<Qqqqqq Q") -- the v2 layout, 56 bytes, still here long
# after the wire went to v3 and 64. A stale stride does not fail, it silently walks off alignment
# and returns numbers that look plausible, which is how this same mistake produced a convincing
# fictional "plateau" in an earlier soak run.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "dashboard" / "server"))
from metrics_wire import RECORD as REC  # noqa: E402


LOCAL = False


def ssh(host, cmd, timeout=60):
    """Run a shell command on the target, or locally with --local.

    Local mode exists because this is a multi-DAY measurement and anything anchored to a laptop
    session is one sleep, VPN drop or terminal close away from a gap in the curve -- which is
    exactly the part of the curve that matters. Run it on the device under nohup and it outlives
    all of that; the CSV can be collected whenever.
    """
    if LOCAL:
        return subprocess.run(["bash", "-lc", cmd], capture_output=True, timeout=timeout)
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, cmd],
                          capture_output=True, timeout=timeout)


def newest_run(host, host_id):
    out = ssh(host, f"ls -t ~/determinism-lab/results/run_*_host{host_id}.bin 2>/dev/null | head -1")
    return out.stdout.decode().strip() or None


def file_size(host, path):
    out = ssh(host, f"stat -c%s {path} 2>/dev/null || echo 0")
    try:
        return int(out.stdout.decode().strip() or 0)
    except ValueError:
        return 0


def tail_records(host, path, n):
    """Last n records of the run file, read over ssh as base64 so the binary survives the pipe."""
    nbytes = n * REC.size
    out = ssh(host, f"tail -c {nbytes} {path} | base64 -w0")
    import base64
    raw = base64.b64decode(out.stdout.decode().strip() or "")
    usable = len(raw) // REC.size * REC.size
    return [REC.unpack_from(raw, i) for i in range(0, usable, REC.size)]


def summarize(vals):
    s = sorted(vals)
    n = len(s)
    q = lambda p: s[min(n - 1, int(p * (n - 1) + 0.5))]
    return {"n": n, "min": round(s[0], 3), "p50": round(q(0.50), 3), "p99": round(q(0.99), 3),
            "max": round(s[-1], 3), "std": round(statistics.pstdev(s), 3) if n > 1 else 0.0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("host")
    ap.add_argument("host_id", type=int)
    ap.add_argument("--interval", type=float, default=300.0, help="seconds between samples")
    ap.add_argument("--samples", type=int, default=600, help="records to read per sample")
    ap.add_argument("--out", default="transport_soak.csv")
    ap.add_argument("--local", action="store_true",
                    help="read the file directly instead of over ssh (run this ON the device, "
                         "under nohup, for a soak that outlives your laptop session)")
    args = ap.parse_args()
    global LOCAL
    LOCAL = args.local

    cols = ["wall", "elapsed_s", "run_id", "run_changed", "n",
            "t1t0_min", "t1t0_p50", "t1t0_p99", "t1t0_max", "t1t0_std", "frames_per_s"]
    fh = open(args.out, "a", newline="")
    w = csv.DictWriter(fh, fieldnames=cols)
    if fh.tell() == 0:
        w.writeheader()
        fh.flush()

    t_start = time.time()
    last_run = None
    last_path = None
    last_size = None
    print(f"sampling {args.host} every {args.interval:.0f}s -> {args.out}   (Ctrl-C to stop)")
    print(f"{'elapsed':>9s} | {'p50 ms':>8s} | {'p99 ms':>8s} | {'max ms':>8s} | {'std':>6s} | run")
    while True:
        try:
            path = newest_run(args.host, args.host_id)
            if not path:
                print("  (no run file — is the app running?)")
                time.sleep(args.interval)
                continue
            # A run file that has STOPPED GROWING means the app died or the run ended. Without
            # this check, tail keeps returning the same bytes and every subsequent sample reports
            # identical statistics -- which reads exactly like a stable measurement and is not one.
            # That is not hypothetical: it produced a convincing "plateau at 12.2 ms" that was
            # nothing but the same 2000 records re-summarised every five minutes for an hour.
            size = file_size(args.host, path)
            if last_size is not None and size == last_size and path == last_path:
                print(f"  STALE: {path} has not grown since the last sample -- the app is not "
                      f"writing. Not recording a sample.", flush=True)
                last_size = size
                time.sleep(args.interval)
                continue
            last_size = size
            last_path = path
            recs = tail_records(args.host, path, args.samples)
            # t0 == 0 means this front-end has no bridge timestamp (webcam path); nothing to track.
            vals = [(r[2] - r[1]) / 1e6 for r in recs if r[1] > 0 and r[2] > r[1]]
            if not vals:
                print("  (no bridge-timestamped records)")
                time.sleep(args.interval)
                continue
            s = summarize(vals)
            run_id = path.rsplit("/", 1)[-1]
            changed = last_run is not None and run_id != last_run
            last_run = run_id
            elapsed = time.time() - t_start
            row = {"wall": time.strftime("%Y-%m-%d %H:%M:%S"), "elapsed_s": round(elapsed),
                   "run_id": run_id, "run_changed": int(changed), "n": s["n"],
                   "t1t0_min": s["min"], "t1t0_p50": s["p50"], "t1t0_p99": s["p99"],
                   "t1t0_max": s["max"], "t1t0_std": s["std"],
                   "frames_per_s": ""}
            w.writerow(row)
            fh.flush()
            print(f"{elapsed/3600:8.2f}h | {s['p50']:8.1f} | {s['p99']:8.1f} | {s['max']:8.1f} | "
                  f"{s['std']:6.2f} | {run_id}{'  <-- RUN CHANGED' if changed else ''}", flush=True)
        except subprocess.TimeoutExpired:
            print("  (ssh timeout; continuing)", flush=True)
        except Exception as exc:                       # never let one bad sample end a multi-day soak
            print(f"  (sample failed: {exc}; continuing)", flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
