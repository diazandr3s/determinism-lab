#!/usr/bin/env python3
"""Correlate an HSB t1-t0 cross-clock observation with sampled FPGA PTP offset.

This is a diagnostic, not a latency estimator.  Correlation can show that PTP offset plausibly
contributes to a trend; absence of correlation does not prove the residual is physical delivery
delay because t1 is a post-receiver host observation and the FPGA frame-counter semantics remain
part of the measurement.

Usage: ``ptp_vs_latency.py <run.bin> <ptp_host<N>.csv>``.  The run's adjacent JSON sidecar is
required and must identify a current HSB artifact.
"""

from __future__ import annotations

import csv
import sys

from run_artifact import ArtifactError, load_sidecar, read_critical_records


def load_run(path: str) -> list[tuple[int, float]]:
    sidecar = load_sidecar(path)
    if sidecar["effective_source"] != "hsb":
        raise ArtifactError(
            f"PTP correlation requires HSB evidence, got {sidecar['effective_source']!r}"
        )
    records = read_critical_records(path)
    if any(record[1] <= 0 for record in records):
        raise ArtifactError("HSB run contains a record without an FPGA frame timestamp")
    return [(record[2], (record[2] - record[1]) / 1e6) for record in records]


def load_ptp(path: str) -> list[tuple[int, int]]:
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {"host_unix_ns", "ofm_ns"}
            if not reader.fieldnames or not required.issubset(reader.fieldnames):
                raise ArtifactError(
                    f"PTP CSV must contain {', '.join(sorted(required))}: {path}"
                )
            rows = []
            for line, record in enumerate(reader, 2):
                if record.get("ofm_ns") == "NaN":
                    continue
                try:
                    rows.append((int(record["host_unix_ns"]), int(record["ofm_ns"])))
                except (TypeError, ValueError) as exc:
                    raise ArtifactError(f"invalid PTP CSV row {line}: {path}") from exc
    except ArtifactError:
        raise
    except OSError as exc:
        raise ArtifactError(f"cannot read PTP CSV {path}: {exc}") from exc
    rows.sort()
    if any(current[0] <= previous[0] for previous, current in zip(rows, rows[1:])):
        raise ArtifactError("PTP CSV host timestamps are duplicate or non-increasing")
    return rows


def bucket(series, t0, width_ns, pick):
    """Collapse a series into time buckets so the two can be compared row by row."""
    out = {}
    for timestamp, value in series:
        out.setdefault((timestamp - t0) // width_ns, []).append(value)
    return {key: pick(values) for key, values in out.items()}


def main(run_path: str, ptp_path: str) -> int:
    try:
        run, ptp = load_run(run_path), load_ptp(ptp_path)
    except ArtifactError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not run or not ptp:
        print("need a non-empty HSB run and non-empty PTP CSV", file=sys.stderr)
        return 1

    origin = min(run[0][0], ptp[0][0])
    width = 60 * 1_000_000_000
    median = lambda values: sorted(values)[len(values) // 2]
    observation = bucket(run, origin, width, median)
    offset = bucket(ptp, origin, width, median)
    keys = sorted(set(observation) & set(offset))
    if len(keys) < 3:
        print(f"only {len(keys)} overlapping minutes — let it run longer", file=sys.stderr)
        return 1

    print(f"{'min':>4s} | {'t1-t0 obs ms':>12s} | {'PTP offset ns':>14s}")
    print("-" * 39)
    for key in keys:
        print(f"{key:4d} | {observation[key]:12.3f} | {offset[key]:14d}")

    obs_change_ms = observation[keys[-1]] - observation[keys[0]]
    offset_change_ms = (offset[keys[-1]] - offset[keys[0]]) / 1e6
    offset_range_ms = (max(offset[key] for key in keys) - min(offset[key] for key in keys)) / 1e6
    print()
    print(f"over {keys[-1] - keys[0]} min: t1-t0 observation moved {obs_change_ms:+.3f} ms")
    print(f"                    PTP offset moved {offset_change_ms:+.3f} ms "
          f"(range {offset_range_ms:.3f} ms)")
    print()

    if abs(obs_change_ms) < 0.05:
        print("OBSERVATION: t1-t0 did not move enough to attribute; collect a longer run.")
    elif abs(offset_change_ms) >= 0.5 * abs(obs_change_ms):
        print("OBSERVATION: PTP offset moved on the same scale as t1-t0; a clock-offset")
        print("component is plausible. This correlation does not quantify physical delivery delay.")
    elif offset_range_ms >= 0.5 * abs(obs_change_ms):
        print("OBSERVATION: PTP offset excursions are on the same scale as the t1-t0 trend;")
        print("inspect lock transitions and link/PTP logs. The evidence does not isolate one cause.")
    else:
        print("OBSERVATION: sampled PTP offset does not explain most of the t1-t0 movement.")
        print("The residual may include receiver-event/queue movement, delivery movement, or")
        print("frame-counter semantics. It is not proof of physical latency; use probe_latency.py")
        print("for an independent physical-response bound.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
