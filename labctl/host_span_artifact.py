"""Run configuration, execution, and sidecar contracts for custom host-span applications.

The generic recorder deliberately knows nothing about application identity.  This module binds a
finalized ``determinism-lab/host-span/v1`` file to the owner-approved instrumentation plan, exact
sample cardinality, executable/source identity, target identity, and catalog metric IDs.  It runs
commands as an argv vector without a shell and never overwrites an artifact or sidecar.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import signal
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Callable

from . import host_span
from .instrumentation_plan import PLAN_SCHEMA, RECORD_CONTRACT, validate_plan_snapshot


CONFIG_SCHEMA = "determinism-lab/host-span-run-config/v1"
MANIFEST_SCHEMA = "determinism-lab/host-span-run/v1"
MAX_JSON_BYTES = 256 * 1024
MAX_SPANS = 64
MAX_CAPTURED_OUTPUT_BYTES = 64 * 1024
MAX_HASHED_FILE_BYTES = 2 * 1024 * 1024 * 1024
PROCESS_TERM_GRACE_SECONDS = 5.0
PROCESS_KILL_GRACE_SECONDS = 2.0
PROCESS_POLL_SECONDS = 0.05
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]{0,79}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_RUN_ID = re.compile(r"run_hostspan_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{12}_host([1-9][0-9]{0,2})")
_SOURCE_IDS = {"hsb", "v4l2", "synthetic"}


class HostSpanArtifactError(ValueError):
    """Raised when a run configuration, execution, or sidecar is not trustworthy."""


def _closed(value: Any, fields: Sequence[str], label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict) or set(value) != set(fields):
        actual = set(value) if isinstance(value, dict) else set()
        raise HostSpanArtifactError(
            f"{label} has a closed schema (missing={sorted(set(fields) - actual)}, "
            f"unknown={sorted(actual - set(fields))})"
        )
    return value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise HostSpanArtifactError(f"{label} must be a stable identifier")
    return value


def _uint(value: Any, label: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise HostSpanArtifactError(f"{label} must be an integer from 0 through {maximum}")
    return value


def _sha256_file(path: pathlib.Path) -> str:
    flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise HostSpanArtifactError(f"evidence file is unavailable: {exc}") from exc
    try:
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode)
                or not 0 <= before.st_size <= MAX_HASHED_FILE_BYTES):
            raise HostSpanArtifactError("evidence file is not a bounded regular file")
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                raise HostSpanArtifactError("evidence file was truncated while hashing")
            digest.update(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise HostSpanArtifactError("evidence file grew while hashing")
        after = os.fstat(descriptor)
        if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            raise HostSpanArtifactError("evidence file changed while hashing")
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _regular_file(path: os.PathLike[str] | str, label: str) -> pathlib.Path:
    candidate = pathlib.Path(path)
    if candidate.is_symlink():
        raise HostSpanArtifactError(f"{label} must not be a symlink")
    try:
        info = candidate.stat()
    except OSError as exc:
        raise HostSpanArtifactError(f"{label} is unavailable: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise HostSpanArtifactError(f"{label} must be a regular file")
    try:
        return candidate.resolve(strict=True)
    except OSError as exc:
        raise HostSpanArtifactError(f"{label} cannot be resolved: {exc}") from exc


def _existing_directory(path: os.PathLike[str] | str, label: str) -> pathlib.Path:
    candidate = pathlib.Path(path)
    if candidate.is_symlink():
        raise HostSpanArtifactError(f"{label} must not be a symlink")
    try:
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise HostSpanArtifactError(f"{label} is unavailable: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise HostSpanArtifactError(f"{label} must be a directory")
    return resolved


def _executable_file(
    path: os.PathLike[str] | str, *, working_directory: pathlib.Path | None = None
) -> pathlib.Path:
    """Resolve one executable name/path without ever invoking a shell.

    Python and common toolchain executables are routinely reached through a PATH entry or a
    platform-managed symlink. Resolve that indirection, then bind and execute the exact regular
    file bytes recorded in the manifest. Other evidence inputs retain the stricter no-symlink
    rule in :func:`_regular_file`.
    """
    raw = os.fspath(path)
    candidate = pathlib.Path(raw)
    if not candidate.is_absolute() and working_directory is not None:
        candidate = working_directory / candidate
    elif candidate.parent == pathlib.Path(".") and not candidate.is_absolute():
        located = shutil.which(raw)
        if located is not None:
            candidate = pathlib.Path(located)
        else:
            raise HostSpanArtifactError("instrumented executable is not on PATH")
    try:
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise HostSpanArtifactError(f"instrumented executable is unavailable: {exc}") from exc
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise HostSpanArtifactError("instrumented executable must be an executable regular file")
    return resolved


def executable_identity(
    path: os.PathLike[str] | str, *, working_directory: os.PathLike[str] | str,
) -> tuple[pathlib.Path, str]:
    """Resolve one workspace executable and bind its exact current bytes."""
    root = _existing_directory(working_directory, "instrumented working directory")
    resolved = _executable_file(path, working_directory=root)
    return resolved, _sha256_file(resolved)


def evidence_file_sha256(path: os.PathLike[str] | str) -> str:
    """Hash one bounded regular evidence file through a no-follow descriptor."""
    return _sha256_file(pathlib.Path(path))


def _process_group_exists(process_group: int) -> bool:
    """Return whether a POSIX process group still has at least one member."""
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The group exists even if a future execution environment drops permission to signal it.
        return True
    return True


def _signal_child(process: subprocess.Popen[bytes], *, force: bool) -> None:
    """Signal the exact child process tree created by :func:`_bounded_process`."""
    if os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass
        return
    try:
        process.kill() if force else process.terminate()
    except OSError:
        # The Windows process handle can race with a natural child exit.
        pass


def _wait_for_child_cleanup(
    process: subprocess.Popen[bytes], *, deadline: float,
) -> bool:
    """Poll for bounded child-tree cleanup without an unbounded ``wait()``."""
    while True:
        direct_child_done = process.poll() is not None
        tree_done = direct_child_done
        if os.name != "nt":
            tree_done = not _process_group_exists(process.pid)
        if direct_child_done and tree_done:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(PROCESS_POLL_SECONDS, remaining))


def _terminate_child(
    process: subprocess.Popen[bytes], *, term_already_sent: bool = False,
) -> None:
    """Gracefully stop a child tree, then force it down within fixed bounds."""
    if not term_already_sent:
        _signal_child(process, force=False)
    if _wait_for_child_cleanup(
            process, deadline=time.monotonic() + PROCESS_TERM_GRACE_SECONDS):
        return
    _signal_child(process, force=True)
    if not _wait_for_child_cleanup(
            process, deadline=time.monotonic() + PROCESS_KILL_GRACE_SECONDS):
        raise HostSpanArtifactError(
            "instrumented child process group remained alive after bounded cleanup"
        )


def _forwarded_signals() -> tuple[int, ...]:
    names = ("SIGHUP", "SIGINT", "SIGTERM", "SIGQUIT") if os.name != "nt" \
        else ("SIGINT", "SIGTERM", "SIGBREAK")
    return tuple(dict.fromkeys(
        int(value) for name in names if (value := getattr(signal, name, None)) is not None
    ))


def _bounded_process(
    command: Sequence[str], *, environment: Mapping[str, str],
    working_directory: pathlib.Path, timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Run one argv while draining, bounding, and retaining only output tails.

    ``subprocess.run(capture_output=True)`` retains every byte emitted by a child. A noisy or
    accidentally verbose application could therefore exhaust controller memory during a long
    finite run. Two daemon readers continuously drain the pipes but keep only a fixed tail; child
    processes never receive a shell and output volume cannot grow this process without bound.
    """
    timed_out = False
    received_signal: int | None = None
    term_forwarded = False
    previous_handlers: dict[int, Any] = {}
    process: subprocess.Popen[bytes] | None = None

    def forward(signum: int, _frame: Any) -> None:
        nonlocal received_signal, term_forwarded
        force = received_signal is not None
        if received_signal is None:
            received_signal = signum
        # This handler deliberately does not raise. The bounded poll loop observes the recorded
        # signal within PROCESS_POLL_SECONDS, while a repeated cancellation escalates immediately.
        if process is not None:
            _signal_child(process, force=force)
            if not force:
                term_forwarded = True

    def restore_handlers() -> None:
        for signum, previous in previous_handlers.items():
            try:
                signal.signal(signum, previous)
            except (OSError, ValueError):
                pass

    # Install forwarding before Popen closes the cancellation window in which an SSH/controller
    # signal could otherwise terminate this process immediately after it created the child.
    if threading.current_thread() is threading.main_thread():
        for signum in _forwarded_signals():
            try:
                previous = signal.getsignal(signum)
                if previous == signal.SIG_IGN:
                    continue
                signal.signal(signum, forward)
            except (OSError, ValueError):
                continue
            previous_handlers[signum] = previous
    if received_signal is not None:
        restore_handlers()
        signal.raise_signal(received_signal)
        raise HostSpanArtifactError(
            f"instrumented command interrupted by signal {received_signal}"
        )

    try:
        process = subprocess.Popen(
            list(command), env=dict(environment), cwd=working_directory,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            start_new_session=os.name != "nt",
        )
    except OSError as exc:
        restore_handlers()
        if received_signal is not None:
            signal.raise_signal(received_signal)
        raise HostSpanArtifactError(f"instrumented command could not start: {exc}") from exc
    except BaseException:
        restore_handlers()
        raise

    streams = (process.stdout, process.stderr)
    captured: list[tuple[bytes, bool] | None] = [None, None]

    def drain(index: int) -> None:
        stream = streams[index]
        tail = bytearray()
        total = 0
        try:
            while stream is not None:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if len(chunk) >= MAX_CAPTURED_OUTPUT_BYTES:
                    tail[:] = chunk[-MAX_CAPTURED_OUTPUT_BYTES:]
                else:
                    tail.extend(chunk)
                    excess = len(tail) - MAX_CAPTURED_OUTPUT_BYTES
                    if excess > 0:
                        del tail[:excess]
        except (OSError, ValueError):
            # The main thread closes inherited pipes after the direct child exits or is killed.
            pass
        captured[index] = (bytes(tail), total > len(tail))

    readers = [threading.Thread(target=drain, args=(index,), daemon=True) for index in range(2)]
    started_readers: list[threading.Thread] = []

    try:
        for reader in readers:
            reader.start()
            started_readers.append(reader)
        deadline = time.monotonic() + timeout
        while process.poll() is None and received_signal is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            time.sleep(min(PROCESS_POLL_SECONDS, remaining))
    finally:
        try:
            descendant_remains = os.name != "nt" and _process_group_exists(process.pid)
            if (timed_out or received_signal is not None or process.poll() is None
                    or descendant_remains):
                _terminate_child(process, term_already_sent=term_forwarded)
        finally:
            restore_handlers()
        # A descendant may inherit a pipe after the direct child exits. Never wait indefinitely
        # for such a process: close our handles and keep the bounded data already drained.
        for reader in started_readers:
            reader.join(timeout=1)
        for stream in streams:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        for reader in started_readers:
            reader.join(timeout=1)

    def text_tail(index: int) -> str:
        raw, truncated = captured[index] or (b"", False)
        decoded = raw.decode("utf-8", errors="replace")
        return ("[earlier output truncated]\n" + decoded) if truncated else decoded

    stdout = text_tail(0)
    stderr = text_tail(1)
    if received_signal is not None:
        # Re-deliver only after child cleanup and handler restoration so the controller preserves
        # its caller's normal signal semantics without leaving the measured application behind.
        signal.raise_signal(received_signal)
        raise HostSpanArtifactError(
            f"instrumented command interrupted by signal {received_signal}"
        )
    if timed_out:
        detail = (stderr or stdout).strip()[-2000:]
        suffix = f": {detail}" if detail else ""
        raise HostSpanArtifactError(
            f"instrumented command timed out after {timeout}s{suffix}"
        )
    return subprocess.CompletedProcess(list(command), process.returncode, stdout, stderr)


def _load_json(path: os.PathLike[str] | str, label: str) -> tuple[pathlib.Path, Any, bytes]:
    candidate = pathlib.Path(path)
    if candidate.is_symlink():
        raise HostSpanArtifactError(f"{label} must not be a symlink")
    flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    try:
        descriptor = os.open(candidate, flags)
    except OSError as exc:
        raise HostSpanArtifactError(f"{label} is unavailable: {exc}") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or not 1 <= before.st_size <= MAX_JSON_BYTES:
            raise HostSpanArtifactError(
                f"{label} must be a regular file between 1 byte and {MAX_JSON_BYTES} bytes"
            )
        chunks = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                raise HostSpanArtifactError(f"{label} was truncated while reading")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise HostSpanArtifactError(f"{label} grew while reading")
        after = os.fstat(descriptor)
        if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            raise HostSpanArtifactError(f"{label} changed while reading")
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)
    try:
        text = raw.decode("utf-8-sig")
        value = json.loads(text, object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, HostSpanArtifactError) as exc:
        raise HostSpanArtifactError(f"{label} is not strict UTF-8 JSON: {exc}") from exc
    return candidate.resolve(strict=True), value, raw


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise HostSpanArtifactError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _span_rows(value: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_SPANS:
        raise HostSpanArtifactError(f"{label} must contain between 1 and {MAX_SPANS} spans")
    rows = []
    ids: set[str] = set()
    wire_ids: set[int] = set()
    for index, item in enumerate(value):
        row = _closed(item, ("id", "wire_id", "label"), f"{label}[{index}]")
        metric_id = _identifier(row["id"], f"{label}[{index}].id")
        wire_id = _uint(row["wire_id"], f"{label}[{index}].wire_id", (1 << 32) - 1)
        if wire_id == 0:
            raise HostSpanArtifactError(f"{label}[{index}].wire_id must be positive")
        display = row["label"]
        if (not isinstance(display, str) or not display or len(display) > 120
                or any(ord(char) < 32 or ord(char) == 127 for char in display)):
            raise HostSpanArtifactError(f"{label}[{index}].label is invalid")
        if metric_id in ids or wire_id in wire_ids:
            raise HostSpanArtifactError(f"{label} contains duplicate IDs")
        ids.add(metric_id)
        wire_ids.add(wire_id)
        rows.append({"id": metric_id, "wire_id": wire_id, "label": display})
    return rows


def config_from_plan(
    plan_path: os.PathLike[str] | str, *, workspace: os.PathLike[str] | str
) -> dict[str, Any]:
    """Create the immutable post-patch run configuration from an owner-approved plan.

    Call this while the plan still validates against its pre-patch source bytes.  Runtime uses the
    resulting digest-bound configuration because the approved source hashes are expected to become
    stale after instrumentation is added.
    """
    # This is the last pre-patch gate: validate and derive from one exact owner-reviewed snapshot.
    plan, raw = validate_plan_snapshot(plan_path, workspace=workspace)
    if not raw or len(raw) > MAX_JSON_BYTES:
        raise HostSpanArtifactError("instrumentation plan has an invalid size")
    if not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA:
        raise HostSpanArtifactError(f"instrumentation plan must use {PLAN_SCHEMA}")
    application = plan.get("application") or {}
    measurement = plan.get("measurement") or {}
    if measurement.get("record_contract") != RECORD_CONTRACT:
        raise HostSpanArtifactError(f"instrumentation plan must use {RECORD_CONTRACT}")
    spans = _span_rows([
        {"id": row.get("id"), "wire_id": row.get("wire_id"), "label": row.get("label")}
        for row in (plan.get("spans") or []) if isinstance(row, dict)
    ], "plan.spans")
    producer_owner = measurement.get("producer_owner")
    if not isinstance(producer_owner, str) or not producer_owner or len(producer_owner) > 160:
        raise HostSpanArtifactError("instrumentation plan has no bounded producer_owner")
    control = measurement.get("instrumentation_control")
    if control not in {"runtime-toggle", "build-toggle"}:
        raise HostSpanArtifactError("instrumentation plan has no supported A/B control")
    return {
        "schema": CONFIG_SCHEMA,
        "application_id": _identifier(application.get("id"), "plan.application.id"),
        "approved_plan_sha256": hashlib.sha256(raw).hexdigest(),
        "producer_owner": producer_owner,
        "instrumentation_control": control,
        "spans": spans,
    }


def validate_config(value: Any) -> dict[str, Any]:
    config = _closed(value, (
        "schema", "application_id", "approved_plan_sha256", "producer_owner",
        "instrumentation_control", "spans",
    ), "run config")
    if config["schema"] != CONFIG_SCHEMA:
        raise HostSpanArtifactError(f"run config schema must equal {CONFIG_SCHEMA}")
    application_id = _identifier(config["application_id"], "run config application_id")
    if not isinstance(config["approved_plan_sha256"], str) \
            or not _SHA256.fullmatch(config["approved_plan_sha256"]):
        raise HostSpanArtifactError("run config approved_plan_sha256 is invalid")
    producer_owner = config["producer_owner"]
    if not isinstance(producer_owner, str) or not producer_owner or len(producer_owner) > 160:
        raise HostSpanArtifactError("run config producer_owner is invalid")
    control = config["instrumentation_control"]
    if control not in {"runtime-toggle", "build-toggle"}:
        raise HostSpanArtifactError("run config instrumentation_control is invalid")
    return {
        "schema": CONFIG_SCHEMA,
        "application_id": application_id,
        "approved_plan_sha256": config["approved_plan_sha256"],
        "producer_owner": producer_owner,
        "instrumentation_control": control,
        "spans": _span_rows(config["spans"], "run config spans"),
    }


def load_config_snapshot(
    path: os.PathLike[str] | str,
) -> tuple[dict[str, Any], bytes, str]:
    """Read and validate one exact prepared-config snapshot."""
    _path, value, raw = _load_json(path, "host-span run config")
    return validate_config(value), raw, hashlib.sha256(raw).hexdigest()


def load_config(path: os.PathLike[str] | str) -> tuple[dict[str, Any], str]:
    config, _raw, digest = load_config_snapshot(path)
    return config, digest


def write_config(
    plan_path: os.PathLike[str] | str, output: os.PathLike[str] | str, *,
    workspace: os.PathLike[str] | str,
) -> dict[str, Any]:
    config = config_from_plan(plan_path, workspace=workspace)
    target = pathlib.Path(output)
    payload = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        with target.open("xb") as stream:
            stream.write(payload)
    except FileExistsError as exc:
        raise HostSpanArtifactError(f"refusing to overwrite run config {target}") from exc
    return config


def _manifest_spans(value: Any) -> list[dict[str, Any]]:
    return _span_rows(value, "manifest spans")


def validate_manifest(
    value: Any,
    *,
    artifact_name: str | None = None,
    expected_host_id: int | None = None,
    expected_device_uuid: str | None = None,
) -> dict[str, Any]:
    manifest = _closed(value, (
        "schema", "record_contract", "run_id", "run_uuid", "host_id", "device_uuid",
        "application_id", "topology", "effective_source", "started_unix_ns",
        "completed_unix_ns", "expected_samples", "sample_start", "record_count",
        "max_records", "spans", "producer_owner", "instrumentation_control",
        "approved_plan_sha256", "run_config_sha256", "artifact_sha256",
        "executable_sha256", "source_revision", "source_dirty", "source_state_sha256",
        "approval_request_sha256", "source_binding_sha256", "runtime_kind",
        "runtime_image_id",
        "qualification",
        "manifest_complete",
    ), "host-span manifest")
    if manifest["schema"] != MANIFEST_SCHEMA or manifest["record_contract"] != host_span.SCHEMA:
        raise HostSpanArtifactError("host-span manifest schema/record contract is unsupported")
    run_id = manifest["run_id"]
    match = _RUN_ID.fullmatch(str(run_id or ""))
    if not match or int(match.group(1)) != manifest.get("host_id"):
        raise HostSpanArtifactError("host-span manifest run_id/host_id is malformed")
    if artifact_name is not None and artifact_name != run_id + ".hspan":
        raise HostSpanArtifactError("host-span manifest run_id does not match artifact filename")
    try:
        run_uuid = str(uuid.UUID(str(manifest["run_uuid"])))
        device_uuid = str(uuid.UUID(str(manifest["device_uuid"])))
    except (ValueError, AttributeError) as exc:
        raise HostSpanArtifactError("host-span manifest UUID is malformed") from exc
    if run_uuid != str(manifest["run_uuid"]).lower() or device_uuid != str(manifest["device_uuid"]).lower():
        raise HostSpanArtifactError("host-span manifest UUID is not canonical")
    host_id = _uint(manifest["host_id"], "manifest host_id", 255)
    if host_id == 0 or (expected_host_id is not None and host_id != expected_host_id):
        raise HostSpanArtifactError("host-span manifest host_id does not match this host")
    if expected_device_uuid is not None and device_uuid != expected_device_uuid:
        raise HostSpanArtifactError("host-span manifest belongs to another device identity")
    if manifest["topology"] != "single-process":
        raise HostSpanArtifactError("host-span/v1 manifest topology must be single-process")
    if manifest["effective_source"] not in _SOURCE_IDS:
        raise HostSpanArtifactError("host-span manifest effective_source is invalid")
    started = _uint(manifest["started_unix_ns"], "started_unix_ns", (1 << 63) - 1)
    completed = _uint(manifest["completed_unix_ns"], "completed_unix_ns", (1 << 63) - 1)
    if started == 0 or completed < started:
        raise HostSpanArtifactError("host-span manifest run timestamps are invalid")
    expected_samples = _uint(manifest["expected_samples"], "expected_samples", 1_000_000)
    sample_start = _uint(manifest["sample_start"], "sample_start", host_span.INVALID_SAMPLE_ID - 1)
    record_count = _uint(manifest["record_count"], "record_count", host_span.HARD_MAX_RECORDS)
    max_records = _uint(manifest["max_records"], "max_records", host_span.HARD_MAX_RECORDS)
    spans = _manifest_spans(manifest["spans"])
    if expected_samples == 0 or max_records != expected_samples * len(spans) \
            or record_count > max_records:
        raise HostSpanArtifactError("host-span manifest record capacity/cardinality is inconsistent")
    if sample_start + expected_samples > host_span.INVALID_SAMPLE_ID:
        raise HostSpanArtifactError("host-span manifest sample range overflows uint64")
    for field in ("approved_plan_sha256", "run_config_sha256", "artifact_sha256",
                  "executable_sha256", "source_state_sha256", "approval_request_sha256",
                  "source_binding_sha256"):
        if not isinstance(manifest[field], str) or not _SHA256.fullmatch(manifest[field]):
            raise HostSpanArtifactError(f"host-span manifest {field} is invalid")
    if not isinstance(manifest["source_revision"], str) \
            or not _REVISION.fullmatch(manifest["source_revision"]):
        raise HostSpanArtifactError("host-span manifest source_revision is invalid")
    if type(manifest["source_dirty"]) is not bool or manifest["manifest_complete"] is not True:
        raise HostSpanArtifactError("host-span manifest boolean provenance is invalid")
    if manifest["runtime_kind"] not in {"native", "managed-hololink-container"}:
        raise HostSpanArtifactError("host-span manifest runtime kind is invalid")
    runtime_image_id = manifest["runtime_image_id"]
    if ((manifest["runtime_kind"] == "native" and runtime_image_id is not None)
            or (manifest["runtime_kind"] == "managed-hololink-container"
                and not _IMAGE_ID.fullmatch(str(runtime_image_id or "")))):
        raise HostSpanArtifactError("host-span manifest runtime image identity is invalid")
    if (not isinstance(manifest["producer_owner"], str) or not manifest["producer_owner"]
            or len(manifest["producer_owner"]) > 160
            or manifest["instrumentation_control"] not in {"runtime-toggle", "build-toggle"}):
        raise HostSpanArtifactError("host-span manifest instrumentation ownership is invalid")
    qualification = _closed(manifest["qualification"], (
        "status", "reason", "valid_records", "invalid_records", "dropped_records",
    ), "host-span manifest qualification")
    if qualification["status"] not in {"experimental", "invalid"}:
        raise HostSpanArtifactError("host-span manifest cannot self-promote beyond experimental")
    counts = []
    for field in ("valid_records", "invalid_records", "dropped_records"):
        counts.append(_uint(qualification[field], f"qualification {field}", record_count))
    if sum(counts) != record_count:
        raise HostSpanArtifactError("host-span manifest qualification counts disagree")
    reason = qualification["reason"]
    if not isinstance(reason, str) or not reason or len(reason) > 500:
        raise HostSpanArtifactError("host-span manifest qualification reason is invalid")
    return dict(manifest)


def run_instrumented(
    *, config_path: os.PathLike[str] | str, executable: os.PathLike[str] | str,
    arguments: Sequence[str], results_dir: os.PathLike[str] | str, host_id: int,
    device_uuid: str, effective_source: str, expected_samples: int, sample_start: int,
    source_revision: str, source_dirty: bool, timeout: int = 3600,
    pre_publish_check: Callable[[], None] | None = None,
    working_directory: os.PathLike[str] | str | None = None,
    expected_config_sha256: str,
    source_state_sha256: str,
    approval_request_sha256: str,
    source_binding_sha256: str,
    runtime_kind: str,
    runtime_image_id: str | None,
    expected_executable_sha256: str,
) -> tuple[dict[str, Any], pathlib.Path, pathlib.Path, int, str, str]:
    """Run one finite instrumented command and atomically publish its strict sidecar."""
    config, config_sha = load_config(config_path)
    if (not isinstance(expected_config_sha256, str)
            or not _SHA256.fullmatch(expected_config_sha256)
            or config_sha != expected_config_sha256):
        raise HostSpanArtifactError(
            "host-span run config does not match the exact SHA-256 returned by prepare"
        )
    execution_root = _existing_directory(
        working_directory if working_directory is not None else pathlib.Path.cwd(),
        "instrumented working directory",
    )
    executable_path = _executable_file(executable, working_directory=execution_root)
    executable_sha256 = _sha256_file(executable_path)
    if (not _SHA256.fullmatch(str(expected_executable_sha256 or ""))
            or executable_sha256 != expected_executable_sha256):
        raise HostSpanArtifactError(
            "instrumented executable bytes differ from the approved target inspection"
        )
    host_id = _uint(host_id, "host_id", 255)
    if host_id == 0:
        raise HostSpanArtifactError("host_id must be between 1 and 255")
    try:
        canonical_device = str(uuid.UUID(device_uuid))
    except (ValueError, AttributeError) as exc:
        raise HostSpanArtifactError("device_uuid must be canonical") from exc
    if canonical_device != str(device_uuid).lower():
        raise HostSpanArtifactError("device_uuid must be canonical")
    if effective_source not in _SOURCE_IDS:
        raise HostSpanArtifactError("effective_source must be hsb, v4l2, or synthetic")
    expected_samples = _uint(expected_samples, "expected_samples", 1_000_000)
    if expected_samples == 0:
        raise HostSpanArtifactError("expected_samples must be positive")
    sample_start = _uint(sample_start, "sample_start", host_span.INVALID_SAMPLE_ID - 1)
    if sample_start + expected_samples > host_span.INVALID_SAMPLE_ID:
        raise HostSpanArtifactError("sample range overflows uint64")
    if (not _REVISION.fullmatch(str(source_revision or "")) or type(source_dirty) is not bool
            or not isinstance(source_state_sha256, str)
            or not _SHA256.fullmatch(source_state_sha256)):
        raise HostSpanArtifactError("source revision/dirty provenance is invalid")
    if (not _SHA256.fullmatch(str(approval_request_sha256 or ""))
            or not _SHA256.fullmatch(str(source_binding_sha256 or ""))):
        raise HostSpanArtifactError("custom approval/source binding provenance is invalid")
    if runtime_kind not in {"native", "managed-hololink-container"}:
        raise HostSpanArtifactError("custom runtime kind is invalid")
    if ((runtime_kind == "native" and runtime_image_id is not None)
            or (runtime_kind == "managed-hololink-container"
                and not _IMAGE_ID.fullmatch(str(runtime_image_id or "")))):
        raise HostSpanArtifactError("custom runtime image identity is invalid")
    if isinstance(arguments, (str, bytes)) or any(not isinstance(item, str) for item in arguments):
        raise HostSpanArtifactError("arguments must be an argv sequence of strings")
    output_dir = _existing_directory(results_dir, "results_dir")
    if not 1 <= timeout <= 86_400:
        raise HostSpanArtifactError("timeout must be between 1 and 86400 seconds")

    run_uuid = str(uuid.uuid4())
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run_id = f"run_hostspan_{stamp}_{run_uuid.replace('-', '')[:12]}_host{host_id}"
    artifact = output_dir / (run_id + ".hspan")
    sidecar = output_dir / (run_id + ".json")
    max_records = expected_samples * len(config["spans"])
    if max_records > host_span.HARD_MAX_RECORDS:
        raise HostSpanArtifactError("expected sample/span product exceeds host-span hard limit")
    environment = dict(os.environ)
    environment.update({
        "DETERMINISM_LAB_INSTRUMENTATION": "1",
        "DETERMINISM_LAB_HOST_SPAN_PATH": str(artifact.resolve()),
        "DETERMINISM_LAB_HOST_SPAN_MAX_RECORDS": str(max_records),
        "DETERMINISM_LAB_HOST_SPAN_IDS": ",".join(
            f"{row['id']}={row['wire_id']}" for row in config["spans"]),
        "DETERMINISM_LAB_EXPECTED_SAMPLES": str(expected_samples),
        "DETERMINISM_LAB_SAMPLE_START": str(sample_start),
        "DETERMINISM_LAB_RUN_ID": run_id,
        "DETERMINISM_LAB_EFFECTIVE_SOURCE": effective_source,
        "DETERMINISM_LAB_SOURCE_BINDING_SHA256": source_binding_sha256,
        "DETERMINISM_LAB_APPROVAL_REQUEST_SHA256": approval_request_sha256,
    })
    if runtime_image_id is not None:
        environment["DETERMINISM_LAB_RUNTIME_IMAGE_ID"] = runtime_image_id
    started = time.time_ns()
    process = _bounded_process(
        [str(executable_path), *arguments], environment=environment,
        working_directory=execution_root, timeout=timeout,
    )
    completed = time.time_ns()
    if process.returncode != 0:
        raise HostSpanArtifactError(
            f"instrumented command exited {process.returncode}: "
            f"{(process.stderr or process.stdout or '').strip()[-2000:]}"
        )
    if _sha256_file(executable_path) != executable_sha256:
        raise HostSpanArtifactError("instrumented executable changed during the run")
    if not artifact.is_file() or artifact.is_symlink():
        raise HostSpanArtifactError("instrumented command did not publish its host-span artifact")
    records = host_span.decode_file(artifact, max_records=max_records)
    counts = {
        status: sum(record.status is status for record in records)
        for status in host_span.Status
    }
    qualification_status = "experimental"
    qualification_reason = (
        "structural/cardinality gates passed; instrumentation overhead and target comparison "
        "remain unqualified"
    )
    try:
        host_span.qualify_records(
            records,
            expected_span_ids=[row["wire_id"] for row in config["spans"]],
            expected_sample_ids=range(sample_start, sample_start + expected_samples),
        )
    except host_span.HostSpanError as exc:
        qualification_status = "invalid"
        qualification_reason = str(exc)[:500]
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "record_contract": host_span.SCHEMA,
        "run_id": run_id,
        "run_uuid": run_uuid,
        "host_id": host_id,
        "device_uuid": canonical_device,
        "application_id": config["application_id"],
        "topology": "single-process",
        "effective_source": effective_source,
        "started_unix_ns": started,
        "completed_unix_ns": completed,
        "expected_samples": expected_samples,
        "sample_start": sample_start,
        "record_count": len(records),
        "max_records": max_records,
        "spans": config["spans"],
        "producer_owner": config["producer_owner"],
        "instrumentation_control": config["instrumentation_control"],
        "approved_plan_sha256": config["approved_plan_sha256"],
        "run_config_sha256": config_sha,
        "artifact_sha256": _sha256_file(artifact),
        "executable_sha256": executable_sha256,
        "source_revision": source_revision,
        "source_dirty": source_dirty,
        "source_state_sha256": source_state_sha256,
        "approval_request_sha256": approval_request_sha256,
        "source_binding_sha256": source_binding_sha256,
        "runtime_kind": runtime_kind,
        "runtime_image_id": runtime_image_id,
        "qualification": {
            "status": qualification_status,
            "reason": qualification_reason,
            "valid_records": counts[host_span.Status.VALID],
            "invalid_records": counts[host_span.Status.INVALID],
            "dropped_records": counts[host_span.Status.DROPPED],
        },
        "manifest_complete": True,
    }
    validate_manifest(
        manifest, artifact_name=artifact.name,
        expected_host_id=host_id, expected_device_uuid=canonical_device,
    )
    # Callers may bind additional mutable provenance (for example, an exact Git status snapshot).
    # The check belongs before the atomic sidecar publication: publishing and then unlinking leaves
    # a race in which the collector can ingest evidence the caller has already rejected.
    if pre_publish_check is not None:
        pre_publish_check()
    payload = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".host-span-sidecar.", dir=output_dir)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, sidecar)
        except FileExistsError as exc:
            raise HostSpanArtifactError(
                "refusing to overwrite an existing host-span sidecar") from exc
        os.unlink(temporary)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return manifest, artifact, sidecar, process.returncode, process.stdout, process.stderr


def verify_artifact_bytes(
    manifest_value: Any, artifact: bytes | bytearray | memoryview, *,
    artifact_name: str | None = None, expected_host_id: int | None = None,
    expected_device_uuid: str | None = None,
) -> tuple[dict[str, Any], tuple[host_span.HostSpanRecord, ...]]:
    """Bind one strict sidecar to the exact finalized artifact bytes and derived outcome state."""
    manifest = validate_manifest(
        manifest_value, artifact_name=artifact_name, expected_host_id=expected_host_id,
        expected_device_uuid=expected_device_uuid,
    )
    if not isinstance(artifact, (bytes, bytearray, memoryview)):
        raise HostSpanArtifactError("host-span artifact must be bytes-like")
    raw = bytes(artifact)
    if hashlib.sha256(raw).hexdigest() != manifest["artifact_sha256"]:
        raise HostSpanArtifactError("host-span artifact SHA-256 does not match its manifest")
    try:
        records = host_span.decode_bytes(raw, max_records=manifest["max_records"])
    except host_span.HostSpanError as exc:
        raise HostSpanArtifactError(str(exc)) from exc
    if len(records) != manifest["record_count"]:
        raise HostSpanArtifactError("host-span record count does not match its manifest")
    counts = {
        status: sum(record.status is status for record in records)
        for status in host_span.Status
    }
    qualification = manifest["qualification"]
    actual_counts = (
        counts[host_span.Status.VALID], counts[host_span.Status.INVALID],
        counts[host_span.Status.DROPPED],
    )
    declared_counts = (
        qualification["valid_records"], qualification["invalid_records"],
        qualification["dropped_records"],
    )
    if actual_counts != declared_counts:
        raise HostSpanArtifactError("host-span outcome counts do not match the artifact")
    qualification_error = None
    try:
        host_span.qualify_records(
            records,
            expected_span_ids=[row["wire_id"] for row in manifest["spans"]],
            expected_sample_ids=range(
                manifest["sample_start"],
                manifest["sample_start"] + manifest["expected_samples"],
            ),
        )
    except host_span.HostSpanError as exc:
        qualification_error = str(exc)
    expected_status = "invalid" if qualification_error else "experimental"
    if qualification["status"] != expected_status:
        raise HostSpanArtifactError(
            "host-span qualification status does not match recomputed cardinality/outcomes"
        )
    return manifest, records


def load_manifest(path: os.PathLike[str] | str, **expected) -> dict[str, Any]:
    candidate, value, _raw = _load_json(path, "host-span manifest")
    artifact_name = candidate.with_suffix(".hspan").name
    return validate_manifest(value, artifact_name=artifact_name, **expected)


__all__ = [
    "CONFIG_SCHEMA", "HostSpanArtifactError", "MANIFEST_SCHEMA", "config_from_plan",
    "evidence_file_sha256", "executable_identity", "load_config", "load_manifest",
    "run_instrumented", "validate_config",
    "validate_manifest", "verify_artifact_bytes", "write_config",
]
