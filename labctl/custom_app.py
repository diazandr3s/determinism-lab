"""Closed, approval-bound request contract for finite custom-application runs."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Sequence

from .errors import ValidationError
from . import host_span
from .host_span_artifact import HostSpanArtifactError, load_config_snapshot


REQUEST_SCHEMA = "determinism-lab/custom-app-run-request/v2"
MAX_ARGUMENTS = 128
MAX_ARGUMENT_BYTES = 32 * 1024
MAX_ARGUMENT_ITEM_BYTES = 4096
MAX_REMOTE_PATH_BYTES = 240
MAX_CATALOG_BYTES = 1024 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_RUN_ID = re.compile(
    r"run_hostspan_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{12}_host([1-9][0-9]{0,2})"
)
_SOURCES = {"synthetic"}


@dataclass(frozen=True)
class PreparedCustomRun:
    request: dict[str, Any]
    request_sha256: str
    config: dict[str, Any]
    config_bytes: bytes

    def preview(self) -> dict[str, Any]:
        verify_prepared_request(self)
        arguments = self.request["arguments"]
        return {
            "schema": self.request["schema"],
            "status": "dry_run",
            "target": self.request["target"],
            "host_id": self.request["host_id"],
            "device_uuid": self.request["device_uuid"],
            "target_fingerprint_sha256": self.request["target_fingerprint_sha256"],
            "application_id": self.request["application_id"],
            "approved_plan_sha256": self.request["approved_plan_sha256"],
            "config_sha256": self.request["config_sha256"],
            "deployment_content_manifest_sha256": self.request[
                "deployment_content_manifest_sha256"
            ],
            "runtime_kind": self.request["runtime_kind"],
            "runtime_image_id": self.request["runtime_image_id"],
            "remote_workspace": "~/" + self.request["remote_workspace"],
            "executable": self.request["executable"],
            "executable_sha256": self.request["executable_sha256"],
            "source_revision": self.request["source_revision"],
            "source_dirty": self.request["source_dirty"],
            "source_state_sha256": self.request["source_state_sha256"],
            "effective_source": self.request["effective_source"],
            "source_binding": self.request["source_binding"],
            "source_binding_sha256": self.request["source_binding_sha256"],
            "expected_samples": self.request["expected_samples"],
            "sample_start": self.request["sample_start"],
            "timeout": self.request["timeout"],
            "approve_unmarked_takeover": self.request["approve_unmarked_takeover"],
            "argument_count": len(arguments),
            "arguments": list(arguments),
            "arguments_sha256": hashlib.sha256(
                _canonical_json(arguments)
            ).hexdigest(),
            "target_effects": [
                "stop the Determinism Lab reference application if it is running",
                "store this exact config under ~/determinism-lab/host-span-configs",
                "run the finite owner wrapper and publish artifact/sidecar under results",
            ],
            "request_sha256": self.request_sha256,
            "approval": (
                "review this preview, then repeat with --apply "
                f"--approve-request-sha256 {self.request_sha256}"
            ),
            "applied": False,
        }


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")


def _sha256(value: Any, label: str) -> str:
    text = str(value or "")
    if not _SHA256.fullmatch(text):
        raise ValidationError(f"{label} must be 64 lowercase hexadecimal characters")
    return text


def _has_control(value: str) -> bool:
    return any(unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in value)


def remote_relative_path(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{label} must be a target-home-relative POSIX path")
    if not value or len(value.encode("utf-8")) > MAX_REMOTE_PATH_BYTES:
        raise ValidationError(
            f"{label} must be 1..{MAX_REMOTE_PATH_BYTES} UTF-8 bytes"
        )
    if _has_control(value):
        raise ValidationError(f"{label} contains control characters")
    path = pathlib.PurePosixPath(value)
    if (path.is_absolute() or not path.parts or path.parts[0] == "~"
            or ".." in path.parts or "." in path.parts
            or path.as_posix() != value):
        raise ValidationError(
            f"{label} must be normalized, relative to the target home, and contain no '.'/'..'"
        )
    return value


def normalize_arguments(values: Sequence[str]) -> list[str]:
    if isinstance(values, (str, bytes)) or len(values) > MAX_ARGUMENTS:
        raise ValidationError(f"custom application accepts at most {MAX_ARGUMENTS} arguments")
    result: list[str] = []
    total = 0
    for value in values:
        if not isinstance(value, str):
            raise ValidationError("custom application arguments must be strings")
        encoded = value.encode("utf-8")
        if len(encoded) > MAX_ARGUMENT_ITEM_BYTES:
            raise ValidationError(
                f"one custom application argument exceeds {MAX_ARGUMENT_ITEM_BYTES} bytes"
            )
        if _has_control(value):
            raise ValidationError("custom application arguments cannot contain control characters")
        total += len(encoded)
        if total > MAX_ARGUMENT_BYTES:
            raise ValidationError(
                f"custom application arguments exceed {MAX_ARGUMENT_BYTES} total bytes"
            )
        result.append(value)
    return result


def _file_snapshot_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _catalog_snapshot(path: pathlib.Path) -> bytes:
    """Read one bounded, stable catalog snapshot without following a path symlink."""
    try:
        path_before = path.lstat()
    except OSError as exc:
        raise ValidationError(f"generated catalog is unavailable: {exc}") from exc
    if (not stat.S_ISREG(path_before.st_mode)
            or not 1 <= path_before.st_size <= MAX_CATALOG_BYTES):
        raise ValidationError(
            "generated catalog must be a regular file between 1 byte and "
            f"{MAX_CATALOG_BYTES} bytes"
        )

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValidationError(f"generated catalog cannot be opened safely: {exc}") from exc
    try:
        descriptor_before = os.fstat(descriptor)
        if (not stat.S_ISREG(descriptor_before.st_mode)
                or not 1 <= descriptor_before.st_size <= MAX_CATALOG_BYTES):
            raise ValidationError(
                "generated catalog must be a bounded regular file"
            )
        if _file_snapshot_identity(descriptor_before) != _file_snapshot_identity(path_before):
            raise ValidationError("generated catalog path changed before it was opened")

        chunks: list[bytes] = []
        remaining = descriptor_before.st_size
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                raise ValidationError("generated catalog was truncated while reading")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise ValidationError("generated catalog grew while reading")
        descriptor_after = os.fstat(descriptor)
        if (_file_snapshot_identity(descriptor_after)
                != _file_snapshot_identity(descriptor_before)):
            raise ValidationError("generated catalog changed while reading")
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)

    try:
        path_after = path.lstat()
    except OSError as exc:
        raise ValidationError(f"generated catalog path changed after reading: {exc}") from exc
    if (not stat.S_ISREG(path_after.st_mode)
            or _file_snapshot_identity(path_after) != _file_snapshot_identity(path_before)):
        raise ValidationError("generated catalog path changed while reading")
    return raw


def _catalog_binding(
    repo: pathlib.Path, config: dict[str, Any], source: str,
) -> dict[str, Any]:
    path = repo / "catalog/catalog.json"
    def unique_pairs(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValidationError(f"generated catalog contains duplicate JSON key {key!r}")
            value[key] = item
        return value
    try:
        raw = _catalog_snapshot(path)
        catalog = json.loads(raw, object_pairs_hook=unique_pairs)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
        raise ValidationError(f"cannot read generated catalog {path}: {exc}") from exc
    applications = catalog.get("applications") if isinstance(catalog, dict) else None
    if not isinstance(applications, list):
        raise ValidationError("generated catalog has no applications list")
    matches = [row for row in applications if isinstance(row, dict)
               and row.get("id") == config["application_id"]]
    if len(matches) != 1:
        raise ValidationError(
            f"catalog must contain exactly one application {config['application_id']!r}"
        )
    app = matches[0]
    if app.get("runner_adapter") != "host-span-artifact" \
            or app.get("topology") != "single-process":
        raise ValidationError(
            "custom application must use the single-process host-span-artifact catalog adapter"
        )
    configured_metrics = [row["id"] for row in config["spans"]]
    if app.get("metric_ids") != configured_metrics:
        raise ValidationError(
            "catalog metric_ids must exactly match the approved run-config span order"
        )
    sources = app.get("source_ids")
    if not isinstance(sources, list) or source not in sources:
        raise ValidationError(
            f"catalog application does not declare effective source {source!r}"
        )
    return app


def _source_binding(source: str) -> dict[str, Any]:
    if source != "synthetic":
        raise ValidationError(
            "phase-1 typed custom runs support synthetic input only; physical custom apps need "
            "a reviewed source-open receipt adapter, while the reference apps support HSB/V4L2"
        )
    return {"schema": "determinism-lab/custom-source-binding/v1", "source": source}


def prepare_custom_run(
    *, repo: pathlib.Path, target: str, host: dict[str, Any], config_path: pathlib.Path,
    expected_config_sha256: str, remote_workspace: str, executable: str,
    source: str, samples: int, sample_start: int, timeout: int,
    arguments: Sequence[str], local_content_manifest_sha256: str,
    approve_unmarked_takeover: bool = False,
) -> PreparedCustomRun:
    """Validate and bind every user-controlled field before any target mutation."""
    expected_config_sha256 = _sha256(expected_config_sha256, "config SHA-256")
    try:
        config, config_bytes, actual_config_sha256 = load_config_snapshot(config_path)
    except HostSpanArtifactError as exc:
        raise ValidationError(str(exc)) from exc
    if actual_config_sha256 != expected_config_sha256:
        raise ValidationError(
            "prepared run config bytes do not match the exact SHA-256 printed by prepare"
        )
    if source not in _SOURCES:
        raise ValidationError(
            "phase-1 typed custom runs support synthetic input only; use the reference apps for "
            "HSB/V4L2 qualification"
        )
    if isinstance(samples, bool) or not isinstance(samples, int) or not 1 <= samples <= 1_000_000:
        raise ValidationError("custom application samples must be between 1 and 1000000")
    if (isinstance(sample_start, bool) or not isinstance(sample_start, int)
            or not 0 <= sample_start < (1 << 64) - 1
            or sample_start + samples > (1 << 64) - 1):
        raise ValidationError("custom application sample range is invalid")
    if samples * len(config["spans"]) > host_span.PILOT_MAX_RECORDS:
        raise ValidationError(
            "custom application sample/span product exceeds the dashboard pilot record limit"
        )
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 86_400:
        raise ValidationError("custom application timeout must be between 1 and 86400 seconds")
    if type(approve_unmarked_takeover) is not bool:
        raise ValidationError("custom application takeover approval must be boolean")

    workspace = remote_relative_path(remote_workspace, label="remote workspace")
    executable = remote_relative_path(executable, label="custom executable")
    arguments = normalize_arguments(arguments)
    host_id = host.get("host_id")
    if isinstance(host_id, bool) or not isinstance(host_id, int) or not 1 <= host_id <= 255:
        raise ValidationError("custom application runs require a registered host ID from 1..255")
    try:
        device_uuid = str(uuid.UUID(str(host.get("device_uuid") or "")))
    except (ValueError, AttributeError) as exc:
        raise ValidationError("custom application runs require a canonical device UUID") from exc
    if device_uuid != str(host.get("device_uuid") or "").lower():
        raise ValidationError("custom application device UUID is not canonical")
    fingerprint = _sha256(host.get("target_fingerprint_sha256"), "target fingerprint")
    readiness = host.get("readiness") or {}
    if readiness.get("deployment") != "ready":
        raise ValidationError("target deployment is not ready; run `labctl deploy HOST --apply`")
    deployment = _sha256(
        (readiness.get("deployment_identity") or {}).get("content_manifest_sha256"),
        "registered deployment content identity",
    )
    local_content = _sha256(local_content_manifest_sha256, "local deployment content identity")
    if deployment != local_content:
        raise ValidationError(
            "registered target deployment does not match this controller checkout; redeploy first"
        )
    source_binding = _source_binding(source)
    source_binding_sha256 = hashlib.sha256(_canonical_json(source_binding)).hexdigest()
    app = _catalog_binding(repo, config, source)
    runtime_kind = app.get("runtime_kind")
    if runtime_kind not in {"native", "managed-hololink-container"}:
        raise ValidationError(
            "custom application catalog entry must declare runtime_kind as native or "
            "managed-hololink-container"
        )
    raw_runtime_image = str((readiness.get("image_identity") or {}).get("image_id") or "")
    runtime_image_id = (
        raw_runtime_image
        if runtime_kind == "managed-hololink-container" and _IMAGE_ID.fullmatch(raw_runtime_image)
        else None
    )
    if runtime_kind == "managed-hololink-container" and runtime_image_id is None:
        raise ValidationError(
            "container custom runs require the target's current immutable Holoscan image identity"
        )

    request = {
        "schema": REQUEST_SCHEMA,
        "target": target,
        "host_id": host_id,
        "device_uuid": device_uuid,
        "target_fingerprint_sha256": fingerprint,
        "deployment_content_manifest_sha256": deployment,
        "runtime_kind": runtime_kind,
        "runtime_image_id": runtime_image_id,
        "application_id": config["application_id"],
        "approved_plan_sha256": config["approved_plan_sha256"],
        "config_sha256": actual_config_sha256,
        "remote_workspace": workspace,
        "executable": executable,
        "effective_source": source,
        "source_binding": source_binding,
        "source_binding_sha256": source_binding_sha256,
        "expected_samples": samples,
        "sample_start": sample_start,
        "timeout": timeout,
        "approve_unmarked_takeover": approve_unmarked_takeover,
        "arguments": arguments,
    }
    # A target inspection adds the exact mutable app identity before any approval digest is shown.
    # These sentinels make it impossible to mistake the local-only request for an approvable one.
    request.update({
        "source_revision": None,
        "source_dirty": None,
        "source_state_sha256": None,
        "executable_sha256": None,
    })
    digest = hashlib.sha256(_canonical_json(request)).hexdigest()
    return PreparedCustomRun(request, digest, config, config_bytes)


def bind_target_app_identity(
    prepared: PreparedCustomRun, identity: Any,
) -> PreparedCustomRun:
    """Return an approvable request bound to one exact remote Git/executable snapshot."""
    verify_prepared_request(prepared, require_target_identity=False)
    expected = {
        "source_revision", "source_dirty", "source_state_sha256", "executable_sha256",
    }
    if not isinstance(identity, dict) or set(identity) != expected:
        raise ValidationError("target custom application inspection returned an invalid identity")
    if not _REVISION.fullmatch(str(identity.get("source_revision") or "")):
        raise ValidationError("target custom application Git revision is invalid")
    if type(identity.get("source_dirty")) is not bool:
        raise ValidationError("target custom application dirty state is invalid")
    if identity["source_dirty"]:
        raise ValidationError(
            "target custom application workspace must be clean and committed for pilot runs"
        )
    for field in ("source_state_sha256", "executable_sha256"):
        if not _SHA256.fullmatch(str(identity.get(field) or "")):
            raise ValidationError(f"target custom application {field} is invalid")
    request = dict(prepared.request)
    request.update(identity)
    digest = hashlib.sha256(_canonical_json(request)).hexdigest()
    return PreparedCustomRun(request, digest, prepared.config, prepared.config_bytes)


def verify_prepared_request(
    value: PreparedCustomRun, *, require_target_identity: bool = True,
) -> None:
    """Defensively prove a prepared value still matches its exact config/request bytes."""
    if not isinstance(value, PreparedCustomRun):
        raise ValidationError("custom application workflow needs a prepared request")
    if hashlib.sha256(_canonical_json(value.request)).hexdigest() != value.request_sha256:
        raise ValidationError("custom application request changed after approval preparation")
    if hashlib.sha256(value.config_bytes).hexdigest() != value.request["config_sha256"]:
        raise ValidationError("custom application config changed after approval preparation")
    if require_target_identity:
        bind_fields = (
            value.request.get("source_revision"), value.request.get("source_dirty"),
            value.request.get("source_state_sha256"), value.request.get("executable_sha256"),
        )
        if (not _REVISION.fullmatch(str(bind_fields[0] or ""))
                or type(bind_fields[1]) is not bool
                or not _SHA256.fullmatch(str(bind_fields[2] or ""))
                or not _SHA256.fullmatch(str(bind_fields[3] or ""))):
            raise ValidationError(
                "custom application request has no exact inspected target app identity"
            )


def validate_runner_response(value: Any, prepared: PreparedCustomRun) -> dict[str, Any]:
    """Validate the small remote response envelope before presenting it as run evidence."""
    expected_fields = {
        "ok", "action", "artifact", "sidecar", "run_id", "application_id",
        "qualification", "artifact_sha256", "sidecar_sha256",
    }
    if not isinstance(value, dict) or set(value) != expected_fields:
        raise ValidationError("custom application runner returned an invalid response envelope")
    request = prepared.request
    run_id = value.get("run_id")
    match = _RUN_ID.fullmatch(str(run_id or ""))
    if (not match or int(match.group(1)) != request["host_id"]
            or value.get("action") != "run"
            or value.get("application_id") != request["application_id"]
            or type(value.get("ok")) is not bool):
        raise ValidationError("custom application runner response identity is invalid")
    for field, suffix in (("artifact", ".hspan"), ("sidecar", ".json")):
        raw = value.get(field)
        if not isinstance(raw, str) or _has_control(raw):
            raise ValidationError(f"custom application runner {field} path is invalid")
        path = pathlib.PurePosixPath(raw)
        if (not path.is_absolute() or len(path.parts) < 4
                or path.parts[-2] != "results" or path.name != run_id + suffix
                or path.parts[-3] != "determinism-lab"):
            raise ValidationError(f"custom application runner {field} path is outside results")
    for field in ("artifact_sha256", "sidecar_sha256"):
        if not _SHA256.fullmatch(str(value.get(field) or "")):
            raise ValidationError(f"custom application runner {field} is invalid")
    qualification = value.get("qualification")
    q_fields = {"status", "reason", "valid_records", "invalid_records", "dropped_records"}
    if not isinstance(qualification, dict) or set(qualification) != q_fields:
        raise ValidationError("custom application runner qualification is invalid")
    if qualification.get("status") not in {"experimental", "invalid"}:
        raise ValidationError("custom application runner qualification status is invalid")
    reason = qualification.get("reason")
    if (not isinstance(reason, str) or not reason or len(reason) > 500
            or _has_control(reason)):
        raise ValidationError("custom application runner qualification reason is invalid")
    counts = []
    for field in ("valid_records", "invalid_records", "dropped_records"):
        count = qualification.get(field)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValidationError("custom application runner record counts are invalid")
        counts.append(count)
    expected_records = request["expected_samples"] * len(prepared.config["spans"])
    if sum(counts) > expected_records:
        raise ValidationError("custom application runner record counts exceed the request")
    if qualification["status"] == "experimental" and sum(counts) != expected_records:
        raise ValidationError(
            "successful custom application record counts do not match the request"
        )
    if value["ok"] is not (qualification["status"] == "experimental"):
        raise ValidationError("custom application runner outcome contradicts qualification")
    return dict(value)
