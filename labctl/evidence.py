"""Fail-closed validation for bounded smoke-run evidence fetched from a target."""

from __future__ import annotations

import base64
import importlib.util
import json
import pathlib
import re
import uuid
from typing import Any

from .errors import ValidationError


_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_GIT_REVISION = re.compile(r"[0-9a-f]{40}")


def _wire_module(repo: pathlib.Path) -> Any:
    path = repo / "dashboard/server/metrics_wire.py"
    if not path.is_file():
        raise ValidationError(f"canonical metrics decoder is missing: {path}")
    spec = importlib.util.spec_from_file_location("determinism_lab_smoke_metrics_wire", path)
    if spec is None or spec.loader is None:
        raise ValidationError(f"cannot load canonical metrics decoder: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wire_record_contract(repo: pathlib.Path) -> tuple[int, int]:
    """Return the canonical (wire version, fixed record size) without duplicating literals."""
    wire = _wire_module(repo)
    return int(wire.VERSION), int(wire.RECORD_SIZE)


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
    wire = _wire_module(repo)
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
    ai_b64: str | None = None,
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
        "transport": "sim",
        "sim_transport": "memory",
        "manifest_complete": True,
        "load": load,
        "frame_limit": expected_frames,
    }
    for key, expected in exact.items():
        actual = sidecar.get(key)
        if type(actual) is not type(expected) or actual != expected:
            raise ValidationError(
                f"smoke sidecar {key}={actual!r}; expected {expected!r} with exact JSON type"
            )
    if not _valid_uuid_v4(sidecar.get("run_uuid")):
        raise ValidationError("smoke sidecar run_uuid is not a canonical UUIDv4")
    if not _valid_uuid(sidecar.get("device_uuid")):
        raise ValidationError("smoke sidecar device_uuid is not a canonical UUID")
    fps = sidecar.get("fps")
    if isinstance(fps, bool) or not isinstance(fps, (int, float)) or float(fps) != 60.0:
        raise ValidationError("smoke sidecar must record the effective 60 fps synthetic rate")
    deadline = sidecar.get("deadline_ms")
    if not isinstance(deadline, (int, float)) or abs(float(deadline) - 1000.0 / 60.0) > 1e-6:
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
        try:
            ai_records = wire.validate_ai_record_sequence(ai_records)
        except ValueError as exc:
            raise ValidationError(f"AI smoke evidence is invalid: {exc}") from exc
        if sidecar.get("engine_path") != expected_engine_path:
            raise ValidationError("load smoke engine_path does not match the verified engine")
        if sidecar.get("engine_sha256") != expected_engine_sha256:
            raise ValidationError("load smoke engine SHA-256 does not match the verified engine")
    elif sidecar.get("ai_model") not in {None, ""}:
        raise ValidationError("no-load smoke unexpectedly records an AI model")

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
