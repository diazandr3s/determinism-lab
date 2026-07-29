#!/usr/bin/env python3
"""Put the FPGA's PTP offset next to photon→memory on one timeline, and name the cause.

Three explanations produce an identical growth rate in `t1 − t0`, which is why measuring the rate
alone settled nothing across several attempts:

    clock drift          the two clocks tick at different rates
    real latency growth  the clocks agree; the bridge genuinely delivers later
    PTP knocked over     the master goes away, the FPGA free-runs, offset steps

They are trivially distinguishable once the FPGA's offset-from-master is sampled *during* the run
(`--ptp-monitor`), because they differ in how the offset behaves while `t1 − t0` moves:

    drift            offset tracks t1-t0, both ramping together
    real latency     offset stays flat while t1-t0 ramps
    PTP knocked over offset is flat then jumps, in steps, around restarts

    ./ptp_vs_latency.py <run.bin> <ptp_host<N>.csv>

Run both on the device, or copy them off; paths are local.
"""

import csv
import struct
import sys

REC = struct.Struct("<Qqqqqq Qq")   # v3: frame, t0, t1, tf, t2, ai, aux, tm


def load_run(path):
    raw = open(path, "rb").read()
    n = len(raw) // REC.size
    out = []
    for i in range(n):
        r = REC.unpack_from(raw, i * REC.size)
        if r[1] > 0 and r[2] > 0:
            out.append((r[2], (r[2] - r[1]) / 1e6))   # (host ns, t1-t0 ms)
    return out


def load_ptp(path):
    rows = []
    with open(path) as fh:
        for rec in csv.DictReader(fh):
            try:
                # "NaN" marks a sample the monitor skipped because the control
                # channel was busy (the other host configuring the bridge).
                if rec["ofm_ns"] == "NaN":
                    continue
                rows.append((int(rec["host_unix_ns"]), int(rec["ofm_ns"])))
            except (KeyError, ValueError):
                continue
    return rows


def bucket(series, t0, width_ns, pick):
    """Collapse a series into time buckets so the two can be compared row by row."""
    out = {}
    for t, v in series:
        out.setdefault((t - t0) // width_ns, []).append(v)
    return {k: pick(v) for k, v in out.items()}


def main(run_path, ptp_path):
    run, ptp = load_run(run_path), load_ptp(ptp_path)
    if not run or not ptp:
        print("need both a v3 run file with bridge timestamps and a non-empty ptp csv")
        return 1

    t0 = min(run[0][0], ptp[0][0])
    W = 60 * 1_000_000_000                       # one-minute buckets
    med = lambda v: sorted(v)[len(v) // 2]
    lat = bucket(run, t0, W, med)
    off = bucket(ptp, t0, W, med)
    keys = sorted(set(lat) & set(off))
    if len(keys) < 3:
        print(f"only {len(keys)} overlapping minutes — let it run longer")
        return 1

    print(f"{'min':>4s} | {'t1-t0 ms':>9s} | {'PTP offset ns':>14s}")
    print("-" * 34)
    for k in keys:
        print(f"{k:4d} | {lat[k]:9.3f} | {off[k]:14d}")

    d_lat_ms = lat[keys[-1]] - lat[keys[0]]
    d_off_ms = (off[keys[-1]] - off[keys[0]]) / 1e6
    span_min = keys[-1] - keys[0]
    off_range_ms = (max(off[k] for k in keys) - min(off[k] for k in keys)) / 1e6

    print()
    print(f"over {span_min} min:  t1-t0 moved {d_lat_ms:+.3f} ms")
    print(f"                 PTP offset moved {d_off_ms:+.3f} ms "
          f"(full range {off_range_ms:.3f} ms)")
    print()

    # The offset accounting for most of the latency change is what makes it drift; the offset
    # staying put while latency moves is what makes it real.
    if abs(d_lat_ms) < 0.05:
        print("VERDICT: t1-t0 did not move enough to attribute. Run longer.")
    elif abs(d_off_ms) >= 0.5 * abs(d_lat_ms):
        print("VERDICT: CLOCK. The offset moved with the latency, so the growth in photon->memory")
        print("         is the two clocks separating, not the bridge delivering later.")
    elif off_range_ms >= 0.5 * abs(d_lat_ms):
        print("VERDICT: PTP INSTABILITY. The offset did not trend, but it moved around by as much")
        print("         as the latency did -- the FPGA is losing and regaining lock. Look for link")
        print("         bounces and ptp4l re-elections around app restarts.")
    else:
        frames = lat[keys[-1]] / (1000 / 60)
        mb = frames * 16.6                        # 4K, 16-bit container
        print("VERDICT: NOT THE CLOCKS. The PTP servo held while photon->memory grew, so the two")
        print("         clocks are not separating. Two possibilities remain, and this script")
        print("         cannot tell them apart -- the arithmetic below can:")
        print()
        print(f"         Frames would have to be genuinely late by {lat[keys[-1]]:.0f} ms, i.e.")
        print(f"         {frames:.0f} frames = {mb:.0f} MB held somewhere in flight.")
        print("         If nothing in the chain has that much memory -- the Lattice CPNX100 has no")
        print("         on-chip memory at all, and the app's frame pool is 8 blocks -- then the")
        print("         frames are NOT late and the TIMESTAMPS are wrong: a frame-timestamp")
        print("         counter that the PTP servo does not discipline.")
        print()
        print("         Ten-second confirmation: wave a hand at the camera and watch the viewer.")
        print("         Visible lag = frames really are late. Instant = only the stamp is.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2]))
