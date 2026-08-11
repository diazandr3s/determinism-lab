"""Fail-closed validation for bounded smoke-run evidence fetched from a target."""

from __future__ import annotations

import base64
import json
import math
import pathlib
import re
import uuid
from typing import Any

from . import metrics_wire
from .errors import ValidationError


_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_GIT_REVISION = re.compile(r"[0-9a-f]{40}")


def wire_record_contract(repo: pathlib.Path) -> tuple[int, int]:
    """Return the canonical (wire version, fixed record size) without duplicating literals."""
    expected = repo / "labctl" / "metrics_wire.py"
    if not expected.is_file():
        raise ValidationError(f"canonical metrics decoder is missing: {expected}")
    return int(metrics_wire.VERSION), int(metrics_wire.RECORD_SIZE)


def decode_records(
    repo: pathlib.Path,
    encoded: str,
    *,
    role: str,
    minimum: int,
    allow_ai_only: bool = False,
) -> tuple[list[tuple[Any, ...]], Any]:
    try:
        raw = base64.b64decode(encoded.strip(), validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValidationError(f"{role} smoke evidence is not valid base64: {exc}") from exc
    if len(raw) > 1024 * 1024:
        raise ValidationError(f"{role} smoke evidence exceeds the 1 MiB controller bound")
    wire = metrics_wire
    if not raw or len(raw) % wire.RECORD_SIZE:
        raise ValidationError(
            f"{role} smoke payload has {len(raw)} bytes; expected a non-empty multiple of "
            f"wire-v{wire.VERSION} record size {wire.RECORD_SIZE}"
        )
    records: list[tuple[Any, ...]] = []
    for offset in range(0, len(raw), wire.RECORD_SIZE):
        record = wire.RECORD.unpack_from(raw, offset)
        try:
            records.append(wire.validate_record_tuple(record, allow_ai_only=allow_ai_only))
        except ValueError as exc:
            raise ValidationError(
                f"{role} smoke record {offset // wire.RECORD_SIZE} is invalid: {exc}"
            ) from exc
    if len(records) < minimum:
        raise ValidationError(
            f"{role} smoke evidence has only {len(records)} valid records; need {minimum}"
        )
    frames = [int(record[0]) for record in records]
    if any(current != previous + 1 for previous, current in zip(frames, frames[1:])):
        raise ValidationError(f"{role} smoke frame indices are not contiguous")
    return records, wire


def _valid_uuid(value: Any) -> bool:
    try:
        return str(uuid.UUID(str(value))) == str(value).lower()
    except (ValueError, TypeError, AttributeError):
        return False


def _valid_uuid_v4(value: Any) -> bool:
    try:
        parsed = uuid.UUID(str(value))
        return str(parsed) == str(value).lower() and parsed.version == 4
    except (ValueError, TypeError, AttributeError):
        return False


def validate_smoke_evidence(
    repo: pathlib.Path,
    *,
    critical_b64: str,
    sidecar_b64: str,
    device_uuid: str,
    host_id: int,
    distributed: bool,
    load: bool,
    expected_frames: int,
    expected_image_id: str,
    expected_deployment_manifest_sha256: str,
    expected_binary_sha256: str,
    expected_engine_path: str | None = None,
    expected_engine_sha256: str | None = None,
    expected_run_id: str | None = None,
    ai_b64: str | None = None,
    expected_greenctx_split: tuple[int, int] | None = None,
) -> dict[str, Any]:
    if (isinstance(host_id, bool) or not isinstance(host_id, int) or not 1 <= host_id <= 255
            or isinstance(expected_frames, bool) or not isinstance(expected_frames, int)
            or not 30 <= expected_frames <= 5000):
        raise ValidationError("smoke expectations require host_id 1..255 and frames 30..5000")
    records, wire = decode_records(
        repo, critical_b64, role="critical", minimum=expected_frames, allow_ai_only=False
    )
    if len(records) != expected_frames:
        raise ValidationError(
            f"critical smoke evidence has {len(records)} records; expected exactly {expected_frames}"
        )
    if any(len(record) < 9 or record[8] <= 0 for record in records):
        raise ValidationError(
            "critical smoke evidence lacks positive CUDA-event Frame Prep timing"
        )
    try:
        sidecar_raw = base64.b64decode(sidecar_b64.strip(), validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValidationError(f"smoke sidecar is not valid base64: {exc}") from exc
    if not sidecar_raw or len(sidecar_raw) > 65536:
        raise ValidationError("smoke sidecar must be between 1 byte and 64 KiB")
    try:
        sidecar = json.loads(sidecar_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"smoke sidecar is not valid JSON: {exc}") from exc
    if not isinstance(sidecar, dict):
        raise ValidationError("smoke sidecar must be a JSON object")

    application = "critical-path-distributed" if distributed else "critical-path"
    topology = "distributed" if distributed else "single"
    expected_knobs = (1 if load else 0) | (8 if expected_greenctx_split else 0)
    exact = {
        "schema_version": 1,
        "wire_version": wire.VERSION,
        "host_id": host_id,
        "device_uuid": device_uuid,
        "application_id": application,
        "topology": topology,
        "distributed": distributed,
        "requested_source": "sim",
        "effective_source": "sim",
        "source": 4,
        "transport": "sim",
        "sim_transport": "memory",
        "video_format": "",
        "manifest_complete": True,
        # A no-sync run changes the measured endpoint and invalidates every metric in the row.
        # Operational readiness must never be established from that diagnostic-only mode.
        "result_sync": True,
        "width": 640,
        "height": 480,
        "camera_mode": 0,
        "show_camera": False,
        "show_depth": False,
        "kernel": "roi",
        "bodies": 65536,
        "ai_input_size": 714,
        "sim_chunk": 0,
        "dynamic_input_dims": True,
        "scheduler": "busypoll",
        "workers": 3,
        "knobs": expected_knobs,
        "knobs_requested": "k3" if expected_greenctx_split else "",
        "knobs_effective": expected_knobs,
        "critical_sms": expected_greenctx_split[0] if expected_greenctx_split else 0,
        "load_sms": expected_greenctx_split[1] if expected_greenctx_split else 0,
        "cuda_mps_requested": False,
        "cuda_mps_active": False,
        "pattern_enabled": False,
        "pattern": 11,
        "exposure": -1,
        "analog_gain": -1,
        "digital_gain": -1,
        "ptp_locked": False,
        "ptp_warm_start": False,
        "ptp_offset_ns": 0,
        "timestamp_contract": "determinism-lab/timestamps/v1",
        "t0_clock": "host_realtime_projected",
        "t0_semantics": "scheduled_frame_time",
        "tm_clock": "host_realtime_projected",
        "tm_semantics": "producer_payload_complete",
        "t1_clock": "host_realtime",
        "t1_semantics": "post_receiver_observation",
        "host_duration_clock": "host_monotonic",
        "tf_t2_encoding": "t1_plus_monotonic_delta",
        "ai_duration_clock": "host_monotonic",
        "load": load,
        "frame_limit": expected_frames,
    }
    for key, expected in exact.items():
        actual = sidecar.get(key)
        if type(actual) is not type(expected) or actual != expected:
            raise ValidationError(
                f"smoke sidecar {key}={actual!r}; expected {expected!r} with exact JSON type"
            )
    if expected_run_id is not None and sidecar.get("run_id") != expected_run_id:
        raise ValidationError(
            f"smoke sidecar run_id={sidecar.get('run_id')!r}; expected {expected_run_id!r}"
        )
    if not isinstance(sidecar.get("run_id"), str) or not sidecar["run_id"] \
            or len(sidecar["run_id"]) > 255:
        raise ValidationError("smoke sidecar run_id is missing or malformed")
    if not _valid_uuid_v4(sidecar.get("run_uuid")):
        raise ValidationError("smoke sidecar run_uuid is not a canonical UUIDv4")
    if not _valid_uuid(sidecar.get("device_uuid")):
        raise ValidationError("smoke sidecar device_uuid is not a canonical UUID")
    fps = sidecar.get("fps")
    if isinstance(fps, bool) or not isinstance(fps, (int, float)) or float(fps) != 60.0:
        raise ValidationError("smoke sidecar must record the effective 60 fps synthetic rate")
    deadline = sidecar.get("deadline_ms")
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(float(deadline))
            or abs(float(deadline) - 1000.0 / 60.0) > 1e-6):
        raise ValidationError("smoke sidecar deadline is inconsistent with 60 fps")
    for field, pattern in (
        ("binary_sha256", _SHA256),
        ("image_id", _IMAGE_ID),
        ("git_revision", _GIT_REVISION),
        ("deployment_manifest_sha256", _SHA256),
    ):
        if not pattern.fullmatch(str(sidecar.get(field, ""))):
            raise ValidationError(f"smoke sidecar has invalid or missing {field}")
    if sidecar.get("image_digest") != sidecar.get("image_id"):
        raise ValidationError("smoke sidecar image digest aliases disagree")
    if sidecar.get("image_id") != expected_image_id:
        raise ValidationError("smoke sidecar image_id does not match this onboarding build")
    if sidecar.get("deployment_manifest_sha256") != expected_deployment_manifest_sha256:
        raise ValidationError(
            "smoke sidecar deployment manifest does not match this onboarding deployment"
        )
    if type(sidecar.get("git_dirty")) is not bool:
        raise ValidationError("smoke sidecar git_dirty must be a JSON boolean")
    for field in ("start_unix_s", "start_unix_ns", "cuda_driver_version"):
        value = sidecar.get(field)
        if type(value) is not int or value <= 0:
            raise ValidationError(f"smoke sidecar {field} must be a positive JSON integer")
    gpu_target = sidecar.get("gpu_target")
    if type(gpu_target) is not int or gpu_target not in {1, 2}:
        raise ValidationError("smoke sidecar gpu_target must be the iGPU or dGPU wire code")
    if not re.fullmatch(r"GPU-[A-Za-z0-9-]{8,128}", str(sidecar.get("gpu_uuid") or "")):
        raise ValidationError("smoke sidecar gpu_uuid is missing or malformed")
    for field in ("gpu_name", "kernel_release"):
        value = sidecar.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValidationError(f"smoke sidecar {field} is missing or malformed")
    if sidecar.get("binary_sha256") != expected_binary_sha256:
        raise ValidationError("smoke binary SHA-256 does not match the just-built topology")

    ai_records: list[tuple[Any, ...]] = []
    if any(record[5] > 0 for record in records):
        raise ValidationError(
            "critical smoke stream contains unkeyed AI durations; AI must use its own stream"
        )
    if load:
        if sidecar.get("ai_model") != "DA3-BASE":
            raise ValidationError("load smoke must record the verified DA3-BASE workload")
        if not _SHA256.fullmatch(str(sidecar.get("engine_sha256", ""))):
            raise ValidationError("load smoke sidecar has invalid or missing engine_sha256")
        if not isinstance(sidecar.get("engine_path"), str) or not sidecar["engine_path"]:
            raise ValidationError("load smoke sidecar has no engine_path")
        if not ai_b64:
            raise ValidationError("load smoke has no independent AI stream evidence")
        ai_records, _ = decode_records(
            repo, ai_b64, role="ai", minimum=min(30, expected_frames), allow_ai_only=True
        )
        if len(ai_records) > expected_frames:
            raise ValidationError(
                f"AI smoke evidence has {len(ai_records)} accepted records; "
                f"the bounded smoke permits at most {expected_frames}"
            )
        try:
            ai_records = wire.validate_ai_record_sequence(ai_records)
        except ValueError as exc:
            raise ValidationError(f"AI smoke evidence is invalid: {exc}") from exc
        observed_attempts = len(ai_records) + int(ai_records[-1][6])
        if observed_attempts > expected_frames:
            raise ValidationError(
                f"AI smoke evidence accounts for {observed_attempts} accepted-or-dropped "
                f"input attempts; the bounded smoke permits at most {expected_frames}"
            )
        if sidecar.get("engine_path") != expected_engine_path:
            raise ValidationError("load smoke engine_path does not match the verified engine")
        if sidecar.get("engine_sha256") != expected_engine_sha256:
            raise ValidationError("load smoke engine SHA-256 does not match the verified engine")
    elif sidecar.get("ai_model") != "":
        raise ValidationError("no-load smoke must explicitly record an empty AI model")

    return {
        "records": len(records),
        "first_frame": int(records[0][0]),
        "last_frame": int(records[-1][0]),
        "ai_records": len(ai_records),
        # This is the cumulative counter snapshot on the last accepted AI record. It is durable
        # and monotonic, but deliberately named "observed": inputs rejected after the last
        # accepted completion cannot create another role record in a bounded smoke run.
        "ai_admission_drops_observed": int(ai_records[-1][6]) if ai_records else 0,
        "ai_input_attempts_observed": (
            len(ai_records) + int(ai_records[-1][6]) if ai_records else 0),
        "run_uuid": sidecar["run_uuid"],
        "binary_sha256": sidecar["binary_sha256"],
        "image_id": sidecar["image_id"],
        "deployment_manifest_sha256": sidecar["deployment_manifest_sha256"],
        "engine_sha256": sidecar.get("engine_sha256") or None,
        "git_dirty": sidecar["git_dirty"],
    }
