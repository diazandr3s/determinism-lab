#!/usr/bin/env python3
"""Estimate a physical gain-step response bound from one finished HSB run.

``--latency-probe`` records the host time of a sensor gain write, while each critical record packs
the observed ROI mean.  The delay until a clear image change is a useful independent, same-host-
clock *response bound*.  It is not exact photon-to-memory latency: sensor register actuation,
exposure scheduling, scene/noise thresholding, receiver observation, and transport are all inside
the bound.  Its intended use is to distinguish gross multi-frame buffering from a prompt physical
response, not to publish a precise latency number.

Usage: ``probe_latency.py <run.bin> <probe_host<N>.csv>``.  The run's adjacent JSON sidecar is
mandatory and must identify a current HSB artifact.
"""

from __future__ import annotations

import csv
import math
import struct
import sys

from run_artifact import ArtifactError, load_sidecar, read_critical_records


def load_run(path: str) -> tuple[list[tuple[int, int, float]], dict]:
    sidecar = load_sidecar(path)
    if sidecar["effective_source"] != "hsb":
        raise ArtifactError(
            f"gain-step response requires HSB evidence, got {sidecar['effective_source']!r}"
        )
    records = read_critical_records(path)
    output = []
    for record in records:
        frame, _t0, t1, _tf, _t2, _ai, aux, _tm = record[:8]
        # roi_mean is the low 32 bits of aux, stored as IEEE-754 float bits.  ``struct`` remains
        # here only for that scalar bit-cast; the record layout comes exclusively from metrics_wire.
        roi = struct.unpack("<f", struct.pack("<I", aux & 0xFFFFFFFF))[0]
        if not math.isfinite(roi):
            raise ArtifactError(f"non-finite ROI mean in frame {frame}")
        output.append((t1, frame, roi))
    output.sort()
    return output, sidecar


def load_steps(path: str) -> list[tuple[int, int]]:
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {"host_unix_ns", "gain"}
            if not reader.fieldnames or not required.issubset(reader.fieldnames):
                raise ArtifactError(
                    f"probe CSV must contain {', '.join(sorted(required))}: {path}"
                )
            steps = []
            for line, record in enumerate(reader, 2):
                try:
                    steps.append((int(record["host_unix_ns"]), int(record["gain"])))
                except (TypeError, ValueError) as exc:
                    raise ArtifactError(f"invalid probe CSV row {line}: {path}") from exc
    except ArtifactError:
        raise
    except OSError as exc:
        raise ArtifactError(f"cannot read probe CSV {path}: {exc}") from exc
    steps.sort()
    if any(current[0] <= previous[0] for previous, current in zip(steps, steps[1:])):
        raise ArtifactError("probe CSV host timestamps are duplicate or non-increasing")
    return steps


def main(run_path: str, probe_path: str) -> int:
    try:
        run, sidecar = load_run(run_path)
        steps = load_steps(probe_path)
    except ArtifactError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not run or not steps:
        print("need a non-empty HSB run and non-empty probe CSV", file=sys.stderr)
        return 1

    try:
        fps = float(sidecar["fps"])
    except (KeyError, TypeError, ValueError) as exc:
        print("sidecar has no numeric fps for frame-equivalent reporting", file=sys.stderr)
        return 1
    if not math.isfinite(fps) or fps <= 0:
        print(f"sidecar has invalid fps {fps!r}", file=sys.stderr)
        return 1

    print(f"{'gain step':>20s} | {'response bound':>15s} | {'frames':>7s} | roi before -> after")
    print("-" * 78)
    results = []
    for write_time, gain in steps:
        before = [record for record in run if record[0] < write_time][-30:]
        after = [record for record in run if record[0] >= write_time][:200]
        if len(before) < 5 or len(after) < 20:
            continue
        base = sorted(record[2] for record in before)[len(before) // 2]
        spread = max(abs(record[2] - base) for record in before) or 1.0
        threshold = max(5 * spread, 0.02 * max(abs(base), 1.0))
        hit = next((record for record in after if abs(record[2] - base) > threshold), None)
        if hit is None:
            print(f"{gain:>20d} | {'no change seen':>15s} |         | base {base:.1f}")
            continue
        delay_ms = (hit[0] - write_time) / 1e6
        frame_equivalent = delay_ms * fps / 1000
        results.append(delay_ms)
        print(f"{'gain -> ' + str(gain):>20s} | {delay_ms:12.1f} ms | "
              f"{frame_equivalent:7.1f} | {base:.1f} -> {hit[2]:.1f}")

    if not results:
        print("\nNo gain steps were detected in the pixel data. The probe may not be running,")
        print("the register write may not change the image, or the detection threshold may be")
        print("too strict. This run provides no physical-response bound.")
        return 1

    median_ms = sorted(results)[len(results) // 2]
    print()
    print(f"median gain-write to detected-image-change bound: {median_ms:.1f} ms "
          f"({median_ms * fps / 1000:.1f} frame periods at {fps:g} fps)")
    print()
    if median_ms < max(120.0, 8 * 1000.0 / fps):
        print("INTERPRETATION: a prompt physical response was observed; gross hundreds-of-")
        print("milliseconds buffering is inconsistent with these detected steps.")
    else:
        print("INTERPRETATION: the physical response bound is large enough to warrant a")
        print("buffering/actuation investigation. It does not locate the delay by itself.")
    print("This bound includes sensor actuation, exposure timing, detection threshold, transport,")
    print("and receiver observation. Do not report it as exact photon-to-memory latency.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
