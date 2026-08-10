"""Strict catalog binding for finalized custom-application host-span artifacts.

The generic runtime and sidecar verifier live in :mod:`labctl`.  This module is the dashboard
boundary: it additionally proves that the manifest describes an observe-only application and
host-clock metrics that are present in the catalog currently serving the browser.  No artifact
can create an ad-hoc metric or silently reuse a wire ID with different semantics.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from labctl import catalog as descriptor_catalog  # noqa: E402
from labctl import host_span  # noqa: E402
from labctl.host_span_artifact import (
    HostSpanArtifactError,
    validate_manifest,
    verify_artifact_bytes,
)


MAX_DASHBOARD_RECORDS = host_span.PILOT_MAX_RECORDS


class HostSpanIngestError(ValueError):
    """Raised when a host-span artifact is unsafe or incompatible with the active catalog."""


def _catalog_row(rows: list[dict[str, Any]], row_id: str, label: str) -> dict[str, Any]:
    matches = [row for row in rows if row.get("id") == row_id]
    if len(matches) != 1:
        raise HostSpanIngestError(f"{label} {row_id!r} does not resolve exactly once")
    return matches[0]


def ingest_host_span(
    manifest_value: Any,
    artifact: bytes | bytearray | memoryview,
    *,
    artifact_name: str,
    expected_host_id: int,
    expected_device_uuid: str,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify and transform one finalized artifact into bounded dashboard state.

    Returned durations are milliseconds because that is the dashboard's public display unit.
    Invalid and dropped outcomes remain explicit counters; they are never converted into latency
    samples and an invalid run is never promoted beyond the manifest's qualification ceiling.
    """
    active_catalog = catalog if catalog is not None else descriptor_catalog.canonical_catalog()
    try:
        descriptor_catalog.validate_catalog(active_catalog)
    except ValueError as exc:
        raise HostSpanIngestError(f"active catalog is invalid: {exc}") from exc

    try:
        # Apply the dashboard's lower capacity ceiling before decoding records or expanding the
        # declared sample range. The generic artifact format intentionally permits a larger bound.
        manifest = validate_manifest(
            manifest_value,
            artifact_name=artifact_name,
            expected_host_id=expected_host_id,
            expected_device_uuid=expected_device_uuid,
        )
    except HostSpanArtifactError as exc:
        raise HostSpanIngestError(str(exc)) from exc

    if manifest["max_records"] > MAX_DASHBOARD_RECORDS:
        raise HostSpanIngestError(
            f"host-span artifact exceeds the dashboard {MAX_DASHBOARD_RECORDS}-record bound"
        )

    try:
        manifest, records = verify_artifact_bytes(
            manifest,
            artifact,
            artifact_name=artifact_name,
            expected_host_id=expected_host_id,
            expected_device_uuid=expected_device_uuid,
        )
    except HostSpanArtifactError as exc:
        raise HostSpanIngestError(str(exc)) from exc

    app = _catalog_row(
        active_catalog["applications"], manifest["application_id"], "application"
    )
    if app.get("runner_adapter") != "host-span-artifact":
        raise HostSpanIngestError(
            "host-span artifacts require an observe-only host-span-artifact application"
        )
    source_id = manifest["effective_source"]
    if source_id not in app.get("source_ids", ()):
        raise HostSpanIngestError(
            f"application {app['id']!r} does not declare source {source_id!r}"
        )

    declared_ids = [row["id"] for row in manifest["spans"]]
    if declared_ids != app.get("metric_ids"):
        raise HostSpanIngestError(
            "host-span manifest metrics must exactly match the application's ordered metric_ids"
        )

    metric_by_wire: dict[int, dict[str, Any]] = {}
    state_fields: list[str] = []
    for declared in manifest["spans"]:
        metric = _catalog_row(active_catalog["metrics"], declared["id"], "metric")
        if metric.get("wire_id") != declared["wire_id"]:
            raise HostSpanIngestError(
                f"metric {declared['id']!r} wire_id does not match the active catalog"
            )
        if metric.get("clock_domain") != "host":
            raise HostSpanIngestError(
                f"metric {declared['id']!r} is not a host-clock span"
            )
        state_field = metric.get("state_field")
        if not isinstance(state_field, str) or not state_field:
            raise HostSpanIngestError(f"metric {declared['id']!r} has no dashboard state field")
        metric_by_wire[declared["wire_id"]] = metric
        state_fields.append(state_field)

    values: dict[str, list[float]] = defaultdict(list)
    sample_ids: set[int] = set()
    invalid_records = 0
    dropped_records = 0
    for record in records:
        metric = metric_by_wire.get(record.span_id)
        if metric is None:  # Defensive: the artifact verifier already enforces exact span IDs.
            raise HostSpanIngestError(f"record has undeclared span wire_id {record.span_id}")
        sample_ids.add(record.sample_id)
        if record.status is host_span.Status.VALID:
            values[metric["state_field"]].append(record.duration_ns / 1_000_000.0)
        elif record.status is host_span.Status.INVALID:
            invalid_records += 1
        elif record.status is host_span.Status.DROPPED:
            dropped_records += 1

    expected_ids = list(range(
        manifest["sample_start"],
        manifest["sample_start"] + manifest["expected_samples"],
    ))
    # Preserve a stable x-axis even for invalid/dropped outcomes. The chart series contain only
    # valid values, while the explicit outcome counters prevent a partial run looking complete.
    return {
        "application": app,
        "manifest": manifest,
        "custom_spans": {field: values.get(field, []) for field in state_fields},
        "sample_ids": expected_ids,
        "observed_sample_ids": sorted(sample_ids),
        "invalid_records": invalid_records,
        "dropped_records": dropped_records,
        "qualification": dict(manifest["qualification"]),
    }


__all__ = ["HostSpanIngestError", "MAX_DASHBOARD_RECORDS", "ingest_host_span"]
