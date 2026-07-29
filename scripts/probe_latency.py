#!/usr/bin/env python3
"""True end-to-end latency, measured from the PIXELS rather than from any timestamp.

Every explanation for the growing photon→memory reading comes down to one question that timestamps
cannot answer, because a timestamp is exactly the thing under suspicion:

    are the frames actually late, or is only the label on them late?

So change something real at the sensor at a known host time, and find which frame the change
arrives in. `--latency-probe` steps the digital gain; `roi_mean` (already recorded per frame) moves
when it lands. The delay between the write and that frame is the honest answer:

    ~1-3 frames  (under ~50 ms)  -> frames are ON TIME; the timestamps are wrong
    ~40 frames   (~700 ms)       -> frames really ARE that late; something is buffering

A 40x separation needs no statistics. This is the hand-wave test, automated.

    ./probe_latency.py <run.bin> <probe_host<N>.csv>
"""

import csv
import struct
import sys

REC = struct.Struct("<Qqqqqq Qq")   # v3: frame, t0, t1, tf, t2, ai, aux, tm


def load_run(path):
    raw = open(path, "rb").read()
    out = []
    for i in range(len(raw) // REC.size):
        frame, t0, t1, tf, t2, ai, aux, tm = REC.unpack_from(raw, i * REC.size)
        # roi_mean is the low 32 bits of aux, stored as float bits.
        roi = struct.unpack("<f", struct.pack("<I", aux & 0xFFFFFFFF))[0]
        out.append((t1, frame, roi))
    return sorted(out)


def main(run_path, probe_path):
    run = load_run(run_path)
    steps = []
    with open(probe_path) as fh:
        for r in csv.DictReader(fh):
            try:
                steps.append((int(r["host_unix_ns"]), int(r["gain"])))
            except (KeyError, ValueError):
                continue
    if not run or not steps:
        print("need a v3 run file and a non-empty probe csv")
        return 1

    print(f"{'gain step at':>20s} | {'delay to change':>15s} | {'frames':>7s} | roi before -> after")
    print("-" * 78)
    results = []
    for t_w, gain in steps:
        before = [r for r in run if r[0] < t_w][-30:]
        after = [r for r in run if r[0] >= t_w][:200]
        if len(before) < 5 or len(after) < 20:
            continue
        base = sorted(x[2] for x in before)[len(before) // 2]
        # The step must clear ordinary scene noise, so require a change several times the
        # pre-step spread rather than any change at all.
        spread = max(abs(x[2] - base) for x in before) or 1.0
        hit = next((r for r in after if abs(r[2] - base) > max(5 * spread, 0.02 * abs(base))), None)
        if hit is None:
            print(f"{gain:>20d} | {'no change seen':>15s} |         | base {base:.1f}")
            continue
        delay_ms = (hit[0] - t_w) / 1e6
        frames = delay_ms / (1000 / 60)
        results.append(delay_ms)
        print(f"{'gain -> ' + str(gain):>20s} | {delay_ms:12.1f} ms | {frames:7.1f} | "
              f"{base:.1f} -> {hit[2]:.1f}")

    if not results:
        print("\nNo gain steps were detected in the pixel data. Either the probe is not running,")
        print("or the gain register write is not changing the image (try a wider gain step).")
        return 1

    med = sorted(results)[len(results) // 2]
    print()
    print(f"median delay from gain write to the change appearing: {med:.1f} ms "
          f"({med / (1000/60):.1f} frames)")
    print()
    if med < 120:
        print("VERDICT: THE FRAMES ARE ON TIME.")
        print("         A real change at the sensor reaches host memory within a couple of frames,")
        print("         so nothing is buffering hundreds of milliseconds of video. The large and")
        print("         growing photon->memory reading is therefore a TIMESTAMP artefact -- the")
        print("         frame-timestamp counter is not disciplined by the PTP servo.")
    else:
        print("VERDICT: THE FRAMES REALLY ARE LATE.")
        print("         A real change at the sensor takes that long to reach host memory, so video")
        print("         genuinely is being buffered somewhere. The timestamps are honest, and the")
        print("         memory to hold it has to exist -- look for DRAM on the carrier board and")
        print("         for queue depth in the receive path.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2]))
