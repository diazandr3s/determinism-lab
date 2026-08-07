"""Strict local reader for one Determinism Lab critical-run artifact pair.

Standalone analysis tools must not infer source semantics from record bytes.  The fixed record has
timestamps, while the adjacent JSON sidecar says which clocks/events produced them.  This module
keeps those tools on the same wire validator and rejects torn, stale, or source-conflicting input.
"""

from __future__ import annotations

import json
import pathlib
import re
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard" / "server"))
from metrics_wire import (  # noqa: E402
    RECORD,
    RECORD_SIZE,
    SOURCE_NAMES,
    VERSION,
    validate_critical_record_sequence,
)


class ArtifactError(ValueError):
    """The run bytes and sidecar cannot be interpreted as one current artifact."""


_SOURCE_CODES = {
    "hsb": {"linux", "coe", "roce"},
    "v4l2": {"usb"},
    "sim": {"sim"},
}
_COMMON_CLOCKS = {
    "timestamp_contract": "determinism-lab/timestamps/v1",
    "t1_clock": "host_realtime",
    "t1_semantics": "post_receiver_observation",
    "host_duration_clock": "host_monotonic",
    "tf_t2_encoding": "t1_plus_monotonic_delta",
    "ai_duration_clock": "host_monotonic",
}
_SOURCE_CLOCKS = {
    "hsb": {
        "t0_clock": "fpga_ptp", "t0_semantics": "hsb_frame_timestamp",
        "tm_clock": "fpga_ptp", "tm_semantics": "hsb_payload_timestamp",
    },
    "sim": {
        "t0_clock": "host_realtime_projected", "t0_semantics": "scheduled_frame_time",
        "tm_clock": "host_realtime_projected", "tm_semantics": "producer_payload_complete",
    },
    "v4l2": {
        "t0_clock": "absent", "t0_semantics": "absent",
        "tm_clock": "absent", "tm_semantics": "absent",
    },
}


def sidecar_path(run_path: str | pathlib.Path) -> pathlib.Path:
    return pathlib.Path(run_path).with_suffix(".json")


def load_sidecar(
    run_path: str | pathlib.Path, explicit_path: str | pathlib.Path | None = None
) -> dict:
    run = pathlib.Path(run_path)
    path = pathlib.Path(explicit_path) if explicit_path else sidecar_path(run)
    try:
        raw = path.read_bytes()
        if len(raw) > 65_536:
            raise ArtifactError(f"sidecar is larger than 65536 bytes: {path}")
        value = json.loads(raw.decode("utf-8"))
    except ArtifactError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArtifactError(f"cannot read current run sidecar {path}: {exc}") from exc
    return validate_sidecar(value, run.stem, location=str(path))


def validate_sidecar(value: object, run_id: str, *, location: str = "sidecar") -> dict:
    """Validate decoded sidecar JSON against one critical run identity."""
    if not isinstance(value, dict):
        raise ArtifactError(f"run sidecar must be a JSON object: {location}")
    required = {
        "schema_version": 1,
        "wire_version": VERSION,
        "manifest_complete": True,
    }
    for key, expected in required.items():
        if value.get(key) != expected:
            raise ArtifactError(
                f"sidecar {key}={value.get(key)!r}, expected {expected!r}: {location}"
            )
    if value.get("run_id") != run_id:
        raise ArtifactError(
            f"sidecar run_id {value.get('run_id')!r} does not match {run_id!r}"
        )
    source = value.get("effective_source")
    if source not in _SOURCE_CODES:
        raise ArtifactError(f"sidecar has invalid effective_source {source!r}")
    source_code = value.get("source")
    observed = SOURCE_NAMES.get(source_code) if type(source_code) is int else None
    if observed not in _SOURCE_CODES[source]:
        raise ArtifactError(
            f"wire source {source_code!r}/{observed!r} conflicts with effective source {source!r}"
        )
    endpoint = value.get("v4l2_endpoint_fingerprint_sha256")
    if source == "v4l2":
        if not isinstance(endpoint, str) or not re.fullmatch(r"[0-9a-f]{64}", endpoint):
            raise ArtifactError("V4L2 sidecar has no valid endpoint fingerprint")
    elif endpoint not in (None, ""):
        raise ArtifactError("non-V4L2 sidecar carries an endpoint fingerprint")
    topology = value.get("topology")
    if topology not in {"single", "distributed"}:
        raise ArtifactError(f"sidecar has invalid topology {topology!r}")
    if type(value.get("result_sync")) is not bool:
        raise ArtifactError("sidecar has no boolean result_sync evidence")
    clocks = {**_COMMON_CLOCKS, **_SOURCE_CLOCKS[source]}
    conflicts = [
        f"{key}={value.get(key)!r}, expected {expected!r}"
        for key, expected in clocks.items() if value.get(key) != expected
    ]
    if conflicts:
        raise ArtifactError("sidecar timestamp contract conflict: " + "; ".join(conflicts))
    return value


def read_critical_records(path: str | pathlib.Path) -> list[tuple]:
    run = pathlib.Path(path)
    try:
        raw = run.read_bytes()
    except OSError as exc:
        raise ArtifactError(f"cannot read run file {run}: {exc}") from exc
    return decode_critical_records(raw, location=str(run))


def decode_critical_records(raw: bytes, *, location: str = "run bytes") -> list[tuple]:
    """Decode a complete byte string; torn tails are invalid rather than rounded away."""
    if len(raw) % RECORD_SIZE:
        raise ArtifactError(
            f"run file has {len(raw) % RECORD_SIZE} trailing byte(s); evidence is torn"
        )
    unpacked = [RECORD.unpack_from(raw, offset)
                for offset in range(0, len(raw), RECORD_SIZE)]
    try:
        return validate_critical_record_sequence(unpacked)
    except ValueError as exc:
        raise ArtifactError(f"invalid critical evidence in {location}: {exc}") from exc
