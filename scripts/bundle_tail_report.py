#!/usr/bin/env python3
"""Recompute rare-tail diagnostics from a verified Determinism Lab result bundle.

The dashboard intentionally reports p99 as its highest standard percentile. A 10,000-sample
diagnostic can also support an observed p99.9, but that value must come from the included fixed-N
wire records rather than interpolation over the JSON summary. This reader verifies the whole ZIP,
supports flat v1 plus wrapped v2/v3/v4 layouts, and never contacts a measured target.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import pathlib
import re
import sys
import zipfile
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from labctl import metrics_wire  # noqa: E402
from labctl.api import DashboardClient, _result_bundle_layout  # noqa: E402
from labctl.errors import LabctlError  # noqa: E402
from labctl.graphics_attestation import verified_graphics_attestation_error  # noqa: E402
from labctl.source_validation import RESULT_QUALIFICATION_POLICY_VERSION  # noqa: E402


MAX_BUNDLE_BYTES = 300 * 1024 * 1024
MAX_BUNDLE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_BUNDLE_MEMBER_BYTES = 64 * 1024 * 1024
MAX_COMPRESSION_RATIO = 1_000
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


def _finite_number(value: Any, label: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LabctlError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise LabctlError(
            f"{label} must be a {'positive ' if positive else ''}finite number"
        )
    return result


def _matching_stat(recorded: Any, calculated: dict[str, Any], label: str) -> None:
    if not isinstance(recorded, dict) or recorded.get("n") != calculated["n"]:
        raise LabctlError(f"{label} raw sample count does not match summary.json")
    for key, calculated_key in (("p99", "p99_ms"), ("max", "max_ms")):
        observed = _finite_number(recorded.get(key), f"{label} summary {key}")
        expected = calculated[calculated_key]
        if expected is None or abs(observed - float(expected)) > 0.0015:
            raise LabctlError(f"{label} raw {key} does not match summary.json")


def _validated_graphics_attestation(row: dict[str, Any], *, required: bool) -> dict | None:
    attestation = row.get("graphics_attestation")
    error = verified_graphics_attestation_error(row)
    if error is None:
        return dict(attestation)
    reasons = row.get("qualification_reasons") or []
    reflected_invalid = row.get("qualification") == "invalid" and error in reasons
    if reflected_invalid:
        if not isinstance(attestation, dict):
            return None
        reflected = dict(attestation)
        reflected["validation_error"] = error
        return reflected
    # Pre-policy rows may lack the structured contract entirely; their raw tails remain useful
    # diagnostics but are never promoted by this tool.
    if not required and attestation is None:
        return None
    raise LabctlError(error)


def _validate_zip_bounds(infos: list[zipfile.ZipInfo]) -> None:
    total = 0
    for info in infos:
        if info.file_size < 0 or info.compress_size < 0:
            raise LabctlError("result bundle contains an invalid ZIP member size")
        if info.file_size > MAX_BUNDLE_MEMBER_BYTES:
            raise LabctlError(
                f"result bundle member {info.filename!r} exceeds the 64 MiB input limit"
            )
        total += info.file_size
        if total > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise LabctlError("result bundle exceeds the 256 MiB uncompressed input limit")
        if info.file_size and (
            info.compress_size == 0 or info.file_size / info.compress_size > MAX_COMPRESSION_RATIO
        ):
            raise LabctlError(
                f"result bundle member {info.filename!r} has an unsafe compression ratio"
            )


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


def _logical_raw_name(
    row: dict[str, Any], role: str, members: dict[str, str]
) -> tuple[str, int]:
    raw_files = row.get("raw_files")
    if not isinstance(raw_files, list) or any(not isinstance(name, str) for name in raw_files):
        raise LabctlError("result row raw_files must be an array of strings")
    pattern = re.compile(rf"-{re.escape(role)}-wire-v([0-9]+)\.bin$")
    candidates = [(name, pattern.search(str(name))) for name in raw_files]
    candidates = [(name, match) for name, match in candidates if match]
    if len(candidates) != 1:
        raise LabctlError(
            f"result {row.get('run_id') or row.get('label')!r} has {len(candidates)} "
            f"{role} raw-evidence paths"
        )
    raw_name, version_match = candidates[0]
    version = int(version_match.group(1))
    try:
        metrics_wire.record_struct(version)
    except ValueError as exc:
        raise LabctlError(str(exc)) from exc
    candidate = pathlib.PurePosixPath(raw_name)
    logical = candidate.as_posix()
    if logical not in members:
        logical = "raw/" + candidate.name
    if logical not in members:
        raise LabctlError(f"result bundle is missing raw evidence {candidate.name!r}")
    return logical, version


def analyze_bundle(path: pathlib.Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
        if size > MAX_BUNDLE_BYTES:
            raise LabctlError("result bundle exceeds the 300 MiB diagnostic input limit")
        body = path.read_bytes()
        # Re-check the bytes actually read so a replacement or growth between stat() and
        # read_bytes() cannot bypass the compressed-input bound.
        if len(body) > MAX_BUNDLE_BYTES:
            raise LabctlError("result bundle exceeds the 300 MiB diagnostic input limit")
    except OSError as exc:
        raise LabctlError(f"cannot read result bundle {path}: {exc}") from exc
    output_rows = []
    try:
        # Analyze the exact byte string that passed verification. Reopening ``path`` would permit
        # a replacement between verification and interpretation.
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            _validate_zip_bounds(archive.infolist())
            # Bounds are checked before the general verifier calls testzip/read on every member.
            DashboardClient._verify_bundle(body)
            archive_root, members = _result_bundle_layout(archive.infolist())
            try:
                manifest = json.loads(archive.read(members["manifest.json"]))
                rows = json.loads(archive.read(members["summary.json"]))
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise LabctlError(f"result bundle summary is invalid: {exc}") from exc
            if not isinstance(manifest, dict):
                raise LabctlError("result bundle manifest must be a JSON object")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise LabctlError("result bundle summary must be an array of result objects")
            bundle_schema = manifest.get("schema")
            manifest_policy = manifest.get("qualification_policy_version")
            if bundle_schema in {
                    "determinism-lab/result-bundle/v3",
                    "determinism-lab/result-bundle/v4",
            } and (
                    manifest_policy != RESULT_QUALIFICATION_POLICY_VERSION
                    or type(manifest_policy) is not int):
                raise LabctlError(
                    "result bundle v3 qualification policy version is unsupported"
                )

            for row in rows:
                raw_files = row.get("raw_files")
                if not isinstance(raw_files, list) or any(
                        not isinstance(name, str) for name in raw_files):
                    raise LabctlError("result row raw_files must be an array of strings")
                if not any("-critical-wire-" in str(name) for name in raw_files):
                    continue
                effective = row.get("effective_config")
                spans = row.get("spans")
                if not isinstance(effective, dict) or not isinstance(spans, dict):
                    raise LabctlError("result row effective_config/spans must be JSON objects")
                critical_name, wire_version = _logical_raw_name(row, "critical", members)
                record = metrics_wire.record_struct(wire_version)
                critical_raw = archive.read(members[critical_name])
                if len(critical_raw) % record.size:
                    raise LabctlError(f"raw evidence {critical_name!r} has a torn record")
                try:
                    critical = metrics_wire.validate_critical_record_sequence([
                        record.unpack_from(critical_raw, offset)
                        for offset in range(0, len(critical_raw), record.size)
                    ])
                except ValueError as exc:
                    raise LabctlError(f"raw evidence {critical_name!r} is invalid: {exc}") from exc

                target = row.get("samples_target")
                if type(target) is not int or target <= 0 or len(critical) != target:
                    raise LabctlError(
                        f"result {row.get('run_id') or row.get('label')!r} has "
                        f"{len(critical)}/{target!r} critical records"
                    )
                # The row's budget_ms is rounded for presentation. Use the exact effective
                # deadline that Capture used to count misses and prove the recomputation agrees.
                deadline_ms = _finite_number(
                    effective.get("deadline_ms"), "effective deadline_ms", positive=True
                )
                critical_stats = _critical_tail(critical, deadline_ms)
                _matching_stat(spans.get("host_path"), critical_stats, "critical host-path")
                recorded_miss_pct = _finite_number(
                    row.get("deadline_miss_pct"), "summary deadline_miss_pct"
                )
                if abs(recorded_miss_pct - round(critical_stats["deadline_miss_pct"], 2)) > 0.001:
                    raise LabctlError(
                        "critical raw deadline misses do not match summary.json"
                    )

                ai_stats = None
                ai_expected = bool(effective.get("load") or effective.get("show_depth"))
                have_ai_raw = any("-ai-wire-" in name for name in raw_files)
                if ai_expected and not have_ai_raw:
                    raise LabctlError("AI-enabled result row is missing AI raw evidence")
                if have_ai_raw:
                    ai_name, ai_wire_version = _logical_raw_name(row, "ai", members)
                    if ai_wire_version != wire_version:
                        raise LabctlError("critical and AI raw evidence use different wire versions")
                    ai_raw = archive.read(members[ai_name])
                    if len(ai_raw) % record.size:
                        raise LabctlError(f"raw evidence {ai_name!r} has a torn record")
                    try:
                        ai_records = metrics_wire.validate_ai_record_sequence([
                            record.unpack_from(ai_raw, offset)
                            for offset in range(0, len(ai_raw), record.size)
                        ])
                    except ValueError as exc:
                        raise LabctlError(f"raw evidence {ai_name!r} is invalid: {exc}") from exc
                    prefix = row.get("ai_evidence_prefix_records", 0)
                    if type(prefix) is not int or prefix != 1:
                        raise LabctlError(
                            "canonical fixed-N AI evidence requires exactly one prefix record"
                        )
                    if len(ai_records) != prefix + target:
                        raise LabctlError(
                            "AI raw record count does not equal prefix plus fixed-N target"
                        )
                    selected = ai_records[prefix:prefix + target]
                    if len(selected) != target:
                        raise LabctlError(
                            f"result {row.get('run_id') or row.get('label')!r} has "
                            f"{len(selected)}/{target} AI records after its prefix"
                        )
                    ai_stats = _summary([record[5] / NS_PER_MS for record in selected])
                    _matching_stat(spans.get("ai"), ai_stats, "AI accepted-work")

                reasons = row.get("qualification_reasons") or []
                if not isinstance(reasons, list) or any(not isinstance(reason, str)
                                                        for reason in reasons):
                    raise LabctlError("result row qualification_reasons must be a string array")
                policy_version = row.get("qualification_policy_version")
                if bundle_schema in {
                        "determinism-lab/result-bundle/v3",
                        "determinism-lab/result-bundle/v4",
                }:
                    if policy_version != manifest_policy or type(policy_version) is not int:
                        raise LabctlError(
                            "result bundle v3 row qualification policy does not match manifest"
                        )
                elif policy_version is None:
                    # Only genuine v1/v2 archives retain the historical diagnostic path. A v3/v4
                    # archive cannot self-downgrade a row to bypass current GDM attestation.
                    policy_version = manifest_policy if type(manifest_policy) is int else 0
                if type(policy_version) is not int or policy_version < 0:
                    raise LabctlError("result row qualification policy version is invalid")
                graphics_attestation = _validated_graphics_attestation(
                    row, required=policy_version >= 6)
                output_rows.append({
                    "label": row.get("label") or "",
                    "repeat": row.get("repeat"),
                    "run_id": row.get("run_id"),
                    "topology": effective.get("topology"),
                    "graphics_enabled": row.get("graphics_enabled"),
                    "qualification": row.get("qualification"),
                    "qualification_reasons": reasons,
                    "graphics_attestation": graphics_attestation,
                    "critical_host_path": critical_stats,
                    "ai_accepted_work": ai_stats,
                })
    except zipfile.BadZipFile as exc:
        raise LabctlError(f"result bundle ZIP is invalid: {exc}") from exc

    if not output_rows:
        raise LabctlError("result bundle has no analyzable critical raw evidence")

    return {
        "schema": "determinism-lab/tail-report/v1",
        "bundle": path.name,
        "bundle_sha256": hashlib.sha256(body).hexdigest(),
        "archive_root": archive_root,
        "runtime_logs": manifest.get("runtime_log_counts") or {},
        "rows": output_rows,
        "note": (
            "Observed p99.9 requires at least 10000 samples per row and is a raw-tail "
            "diagnostic; it does not replace the bundle qualification decision. "
            "Policy-v6+ rows bind graphics_enabled to verified pre/post GDM observations; older "
            "rows carry only the legacy recorded pre-capture state."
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
    except (LabctlError, OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"bundle_tail_report: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print(f"Bundle: {report['bundle']} ({report['archive_root'] or 'flat v1'})")
    print(f"SHA-256: {report['bundle_sha256']}")
    if report.get("runtime_logs"):
        counts = report["runtime_logs"]
        print(f"Runtime logs: {counts.get('complete', 0)} complete, "
              f"{counts.get('unavailable', 0)} unavailable")
    for row in report["rows"]:
        critical = row["critical_host_path"]
        graphics = row["graphics_enabled"]
        graphics_attestation = row["graphics_attestation"] or {}
        reasons = "; ".join(row["qualification_reasons"])
        print(
            f"{row['label'] or row['run_id']} r{row['repeat']} "
            f"{row['topology'] or '?'} "
            f"recorded_gdm={'active' if graphics is True else 'inactive' if graphics is False else 'unknown'} "
            f"gdm_attestation={
                'invalid' if graphics_attestation.get('validation_error') else
                graphics_attestation.get('status') or 'legacy'} "
            f"qualification={row['qualification'] or 'unknown'}"
        )
        if reasons:
            print(f"  qualification reasons: {reasons}")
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
