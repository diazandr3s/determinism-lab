#!/usr/bin/env python3
"""Recompute rare-tail diagnostics from a verified Determinism Lab result bundle.

The dashboard intentionally reports p99 as its highest standard percentile. A 10,000-sample
diagnostic can also support an observed p99.9, but that value must come from the included fixed-N
wire records rather than interpolation over the JSON summary. This reader verifies the whole ZIP,
supports flat v1 and wrapped v2 layouts, and never contacts a measured target.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
import zipfile
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard" / "server"))

import metrics_wire  # noqa: E402
from labctl.api import DashboardClient, _result_bundle_layout  # noqa: E402
from labctl.errors import LabctlError  # noqa: E402


MAX_BUNDLE_BYTES = 300 * 1024 * 1024
NS_PER_MS = 1_000_000


def _nearest_rank(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(percentile * len(ordered)) - 1))
    return ordered[index]


def _summary(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p99_ms": _nearest_rank(values, 0.99),
        # Fewer observations cannot resolve a one-in-a-thousand rank. Keep it unavailable rather
        # than printing a maximum with a percentile label it has not earned.
        "p99_9_ms": _nearest_rank(values, 0.999) if len(values) >= 10_000 else None,
        "max_ms": max(values) if values else None,
    }


def _critical_tail(records: list[tuple], budget_ms: float) -> dict[str, Any]:
    values = [(record[4] - record[2]) / NS_PER_MS for record in records]
    missed_frames = [int(record[0]) for record, value in zip(records, values)
                     if value > budget_ms]
    severe = sum(value > 2 * budget_ms for value in values)
    clusters: list[list[int]] = []
    for frame in missed_frames:
        if not clusters or frame != clusters[-1][-1] + 1:
            clusters.append([frame])
        else:
            clusters[-1].append(frame)
    result = _summary(values)
    result.update({
        "deadline_ms": budget_ms,
        "deadline_misses": len(missed_frames),
        "deadline_miss_pct": 100.0 * len(missed_frames) / len(values) if values else None,
        "over_two_deadlines": severe,
        "miss_clusters": len(clusters),
        "largest_miss_cluster": max((len(cluster) for cluster in clusters), default=0),
    })
    return result


def _logical_raw_name(row: dict[str, Any], role: str, members: dict[str, str]) -> str:
    candidates = [
        str(name) for name in row.get("raw_files") or []
        if f"-{role}-wire-v{metrics_wire.VERSION}.bin" in str(name)
    ]
    if len(candidates) != 1:
        raise LabctlError(
            f"result {row.get('run_id') or row.get('label')!r} has {len(candidates)} "
            f"{role} raw-evidence paths"
        )
    candidate = pathlib.PurePosixPath(candidates[0])
    logical = candidate.as_posix()
    if logical not in members:
        logical = "raw/" + candidate.name
    if logical not in members:
        raise LabctlError(f"result bundle is missing raw evidence {candidate.name!r}")
    return logical


def analyze_bundle(path: pathlib.Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
        if size > MAX_BUNDLE_BYTES:
            raise LabctlError("result bundle exceeds the 300 MiB diagnostic input limit")
        body = path.read_bytes()
    except OSError as exc:
        raise LabctlError(f"cannot read result bundle {path}: {exc}") from exc
    DashboardClient._verify_bundle(body)

    output_rows = []
    try:
        with zipfile.ZipFile(path) as archive:
            archive_root, members = _result_bundle_layout(archive.infolist())
            try:
                rows = json.loads(archive.read(members["summary.json"]))
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise LabctlError(f"result bundle summary is invalid: {exc}") from exc
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise LabctlError("result bundle summary must be an array of result objects")

            for row in rows:
                raw_files = row.get("raw_files") or []
                if not any("-critical-wire-" in str(name) for name in raw_files):
                    continue
                critical_name = _logical_raw_name(row, "critical", members)
                critical_raw = archive.read(members[critical_name])
                if len(critical_raw) % metrics_wire.RECORD_SIZE:
                    raise LabctlError(f"raw evidence {critical_name!r} has a torn record")
                try:
                    critical = metrics_wire.validate_critical_record_sequence([
                        metrics_wire.RECORD.unpack_from(critical_raw, offset)
                        for offset in range(0, len(critical_raw), metrics_wire.RECORD_SIZE)
                    ])
                except ValueError as exc:
                    raise LabctlError(f"raw evidence {critical_name!r} is invalid: {exc}") from exc

                target = row.get("samples_target")
                if type(target) is not int or target <= 0 or len(critical) != target:
                    raise LabctlError(
                        f"result {row.get('run_id') or row.get('label')!r} has "
                        f"{len(critical)}/{target!r} critical records"
                    )
                budget_ms = row.get("budget_ms")
                if isinstance(budget_ms, bool) or not isinstance(budget_ms, (int, float)) \
                        or not math.isfinite(float(budget_ms)) or float(budget_ms) <= 0:
                    raise LabctlError("result row has no positive finite deadline budget")
                critical_stats = _critical_tail(critical, float(budget_ms))

                recorded = ((row.get("spans") or {}).get("host_path") or {})
                if (recorded.get("n") != critical_stats["n"]
                        or recorded.get("p99") is None
                        or abs(float(recorded["p99"]) - float(critical_stats["p99_ms"])) > 0.0015):
                    raise LabctlError(
                        f"result {row.get('run_id') or row.get('label')!r} raw host-path "
                        "statistics do not match summary.json"
                    )

                ai_stats = None
                if any("-ai-wire-" in str(name) for name in raw_files):
                    ai_name = _logical_raw_name(row, "ai", members)
                    ai_raw = archive.read(members[ai_name])
                    if len(ai_raw) % metrics_wire.RECORD_SIZE:
                        raise LabctlError(f"raw evidence {ai_name!r} has a torn record")
                    try:
                        ai_records = metrics_wire.validate_ai_record_sequence([
                            metrics_wire.RECORD.unpack_from(ai_raw, offset)
                            for offset in range(0, len(ai_raw), metrics_wire.RECORD_SIZE)
                        ])
                    except ValueError as exc:
                        raise LabctlError(f"raw evidence {ai_name!r} is invalid: {exc}") from exc
                    prefix = row.get("ai_evidence_prefix_records", 0)
                    if type(prefix) is not int or prefix not in (0, 1):
                        raise LabctlError("result row has invalid AI prefix metadata")
                    selected = ai_records[prefix:prefix + target]
                    if len(selected) != target:
                        raise LabctlError(
                            f"result {row.get('run_id') or row.get('label')!r} has "
                            f"{len(selected)}/{target} AI records after its prefix"
                        )
                    ai_stats = _summary([record[5] / NS_PER_MS for record in selected])

                effective = row.get("effective_config") or {}
                output_rows.append({
                    "label": row.get("label") or "",
                    "repeat": row.get("repeat"),
                    "run_id": row.get("run_id"),
                    "topology": effective.get("topology"),
                    "graphics_enabled": row.get("graphics_enabled"),
                    "qualification": row.get("qualification"),
                    "critical_host_path": critical_stats,
                    "ai_accepted_work": ai_stats,
                })
    except zipfile.BadZipFile as exc:
        raise LabctlError(f"result bundle ZIP is invalid: {exc}") from exc

    return {
        "schema": "determinism-lab/tail-report/v1",
        "bundle": path.name,
        "archive_root": archive_root,
        "rows": output_rows,
        "note": (
            "Observed p99.9 requires at least 10000 samples per row and is a raw-tail "
            "diagnostic; it does not replace the bundle qualification decision."
        ),
    }


def _fmt(value: Any) -> str:
    return "n/a" if value is None else f"{float(value):.3f}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=pathlib.Path)
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    try:
        report = analyze_bundle(args.bundle)
    except (LabctlError, OSError, ValueError) as exc:
        print(f"bundle_tail_report: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print(f"Bundle: {report['bundle']} ({report['archive_root'] or 'flat v1'})")
    for row in report["rows"]:
        critical = row["critical_host_path"]
        graphics = row["graphics_enabled"]
        print(
            f"{row['label'] or row['run_id']} r{row['repeat']} "
            f"{row['topology'] or '?'} graphics={'on' if graphics is True else 'off' if graphics is False else 'unknown'}"
        )
        print(
            f"  critical n={critical['n']} p99={_fmt(critical['p99_ms'])} ms "
            f"p99.9={_fmt(critical['p99_9_ms'])} ms max={_fmt(critical['max_ms'])} ms; "
            f"deadline misses={critical['deadline_misses']} "
            f"({_fmt(critical['deadline_miss_pct'])}%), >2x={critical['over_two_deadlines']}, "
            f"clusters={critical['miss_clusters']} "
            f"(largest {critical['largest_miss_cluster']})"
        )
        ai = row["ai_accepted_work"]
        if ai:
            print(
                f"  AI accepted n={ai['n']} p99={_fmt(ai['p99_ms'])} ms "
                f"p99.9={_fmt(ai['p99_9_ms'])} ms max={_fmt(ai['max_ms'])} ms"
            )
    print(report["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
