"""Closed instrumentation-plan validation and bounded source inventory.

This module is controller-side planning support.  It does not patch source, run builds, launch
applications, or turn a plan file into approval.  Phase 1 deliberately accepts only same-host,
same-process host-monotonic spans with one producer and exact per-sample cardinality.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import threading
from typing import Any, Iterable, Mapping


PLAN_SCHEMA = "determinism-lab/application-instrumentation-plan/v1"
INVENTORY_SCHEMA = "determinism-lab/application-instrumentation-inventory/v1"
RECORD_CONTRACT = "determinism-lab/host-span/v1"

MAX_PLAN_BYTES = 256 * 1024
DEFAULT_MAX_FILES = 2_000
DEFAULT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_FILE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_SIGNALS = 5_000
HARD_MAX_FILES = 20_000
HARD_MAX_TOTAL_BYTES = 512 * 1024 * 1024
HARD_MAX_FILE_BYTES = 32 * 1024 * 1024
HARD_MAX_SIGNALS = 50_000
MAX_INVENTORY_PATH_BYTES = 16 * 1024
HARD_MAX_GIT_LISTING_BYTES = 64 * 1024 * 1024
GIT_LISTING_TIMEOUT_SECONDS = 30

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]{0,79}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IGNORED_DIRECTORIES = frozenset({".git", "__pycache__", "build", "node_modules"})
_LANGUAGE_BY_SUFFIX = {
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "cpp-header",
    ".hh": "cpp-header",
    ".hpp": "cpp-header",
    ".hxx": "cpp-header",
    ".cu": "cuda",
    ".cuh": "cuda-header",
    ".py": "python",
    ".cmake": "cmake",
}

# Signals are evidence for review, not semantic conclusions.  Patterns intentionally favor a small
# false-positive rate over pretending that a textual scan can prove execution behavior.
_SIGNALS = (
    ("cuda-event", re.compile(r"\b(?:cudaEvent\w*|CUevent)\b"), "cuda"),
    ("cuda-api", re.compile(r"\b(?:cuda[A-Z]\w*|cuLaunchKernel)\b"), "cuda"),
    ("async", re.compile(
        r"\b(?:async|await|co_await|std::async|std::future|std::promise|std::thread|"
        r"jthread|receive_cuda_stream|create_task)\b"), "async"),
    ("distributed", re.compile(
        r"\b(?:UCX\w*|ucx\w*|MPI(?:_[A-Za-z]\w*)?|grpc|socket|multiprocessing|subprocess)\b"),
     "distributed"),
    ("clock-monotonic", re.compile(
        r"\b(?:CLOCK_MONOTONIC(?:_RAW)?|steady_clock|monotonic_ns)\b"), None),
    ("clock-wall", re.compile(
        r"\b(?:CLOCK_REALTIME|system_clock|time\.time(?:_ns)?)\b"), None),
    ("holoscan-application", re.compile(r"\bholoscan::Application\b"), None),
    ("holoscan-operator", re.compile(r"\bholoscan::Operator\b"), None),
    ("holoscan-python-application", re.compile(
        r"(?:\bfrom\s+holoscan(?:\.core)?\s+import\s+[^\n#]*\bApplication\b|"
        r"\bclass\s+[A-Za-z_]\w*\s*\([^\n)]*\bApplication\b)"), None),
    ("holoscan-python-operator", re.compile(
        r"(?:\bfrom\s+holoscan(?:\.core)?\s+import\s+[^\n#]*\bOperator\b|"
        r"\bclass\s+[A-Za-z_]\w*\s*\([^\n)]*\bOperator\b)"), None),
    ("holoscan-compose", re.compile(r"\bdef\s+compose\s*\("), None),
    ("compute-entry", re.compile(r"\bcompute\s*\("), None),
)


class InstrumentationPlanError(ValueError):
    """Raised when a plan or inventory input violates the closed contract."""


def _bounded_text(value: Any, label: str, *, maximum: int = 240) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise InstrumentationPlanError(
            f"{label} must be a non-empty string of at most {maximum} characters"
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise InstrumentationPlanError(f"{label} must not contain control characters")
    return value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise InstrumentationPlanError(f"{label} must be a stable identifier")
    return value


def _closed_object(value: Any, fields: Iterable[str], label: str) -> Mapping[str, Any]:
    expected = set(fields)
    if not isinstance(value, dict):
        raise InstrumentationPlanError(f"{label} must be an object")
    actual = set(value)
    if actual != expected:
        missing = sorted(expected - actual)
        unknown = sorted(actual - expected)
        detail = []
        if missing:
            detail.append("missing=" + ",".join(missing))
        if unknown:
            detail.append("unknown=" + ",".join(unknown))
        raise InstrumentationPlanError(f"{label} has a closed schema ({'; '.join(detail)})")
    return value


def _relative_path(value: Any, label: str, *, allow_dot: bool = False) -> pathlib.PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value:
        raise InstrumentationPlanError(f"{label} must be a non-empty POSIX relative path")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise InstrumentationPlanError(f"{label} contains a control character")
    path = pathlib.PurePosixPath(value)
    if path.is_absolute() or any(part in ("", "..") for part in path.parts):
        raise InstrumentationPlanError(f"{label} must not be absolute or escape its root")
    if path.as_posix() != value or (value == "." and not allow_dot):
        raise InstrumentationPlanError(f"{label} must be normalized")
    return path


def _ensure_limit(name: str, value: Any, hard_maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= hard_maximum:
        raise InstrumentationPlanError(
            f"{name} must be an integer from 1 through {hard_maximum}"
        )
    return value


def _workspace(path: os.PathLike[str] | str) -> pathlib.Path:
    raw = pathlib.Path(path)
    if raw.is_symlink():
        raise InstrumentationPlanError("workspace must not be a symlink")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise InstrumentationPlanError(f"workspace is unavailable: {exc}") from exc
    if not resolved.is_dir():
        raise InstrumentationPlanError("workspace must be a directory")
    return resolved


def _workspace_candidate(
    base: pathlib.Path,
    workspace_input: os.PathLike[str] | str,
    value: os.PathLike[str] | str,
) -> pathlib.Path:
    """Map an absolute path through the caller's lexical workspace spelling.

    macOS commonly spells the same temporary directory as both /var/... and /private/var/....
    Map only the trusted workspace prefix, then inspect every path component below the canonical
    workspace so this compatibility does not erase application-level symlinks.
    """
    raw = pathlib.Path(value)
    if not raw.is_absolute():
        return base / raw
    lexical_workspace = pathlib.Path(os.path.abspath(os.fspath(workspace_input)))
    try:
        relative = raw.relative_to(lexical_workspace)
    except ValueError:
        return raw
    return base / relative


def _reject_symlink_chain(base: pathlib.Path, target: pathlib.Path, label: str) -> None:
    try:
        relative = target.relative_to(base)
    except ValueError as exc:
        raise InstrumentationPlanError(f"{label} escapes the workspace") from exc
    current = base
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise InstrumentationPlanError(f"{label} traverses symlink {current.relative_to(base)}")


def _inside(base: pathlib.Path, relative: pathlib.PurePosixPath, label: str) -> pathlib.Path:
    candidate = base.joinpath(*relative.parts)
    _reject_symlink_chain(base, candidate, label)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise InstrumentationPlanError(f"{label} is unavailable: {exc}") from exc
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise InstrumentationPlanError(f"{label} escapes the workspace") from exc
    return resolved


def _read_text_file(path: pathlib.Path, *, maximum: int, label: str) -> tuple[bytes, str]:
    try:
        info = path.stat()
    except OSError as exc:
        raise InstrumentationPlanError(f"{label} cannot be inspected: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise InstrumentationPlanError(f"{label} must be a regular file")
    if info.st_size > maximum:
        raise InstrumentationPlanError(f"{label} exceeds the {maximum}-byte per-file limit")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InstrumentationPlanError(f"{label} cannot be read: {exc}") from exc
    if len(raw) > maximum:  # defend against a replacement that races the stat above
        raise InstrumentationPlanError(f"{label} exceeds the {maximum}-byte per-file limit")
    if b"\0" in raw:
        raise InstrumentationPlanError(f"{label} is binary (contains NUL bytes)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InstrumentationPlanError(f"{label} is binary or not UTF-8 text") from exc
    return raw, text


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InstrumentationPlanError(f"JSON contains duplicate key {key!r}")
        result[key] = value
    return result


def load_plan(path: os.PathLike[str] | str) -> Any:
    """Load one bounded UTF-8 JSON plan while rejecting duplicate object keys."""
    plan_path = pathlib.Path(path)
    if plan_path.is_symlink():
        raise InstrumentationPlanError("plan file must not be a symlink")
    raw, text = _read_text_file(plan_path, maximum=MAX_PLAN_BYTES, label="plan file")
    if len(raw) > MAX_PLAN_BYTES:  # defensive against a racing replacement after stat
        raise InstrumentationPlanError(f"plan file exceeds {MAX_PLAN_BYTES} bytes")
    if text.startswith("\ufeff"):  # accept the UTF-8 BOM commonly emitted by Windows editors
        text = text[1:]
    try:
        return json.loads(text, object_pairs_hook=_unique_object_pairs)
    except InstrumentationPlanError:
        raise
    except (json.JSONDecodeError, RecursionError) as exc:
        raise InstrumentationPlanError(f"plan file is not valid JSON: {exc}") from exc


def validate_plan_snapshot(
    path: os.PathLike[str] | str,
    *,
    workspace: os.PathLike[str] | str,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> tuple[Mapping[str, Any], bytes]:
    """Validate and return the exact plan bytes consumed by the validator.

    The plan is intentionally read once. Returning that same immutable snapshot prevents a path
    replacement between validation and the caller's plan digest/config derivation.
    """
    base = _workspace(workspace)
    candidate = _workspace_candidate(base, workspace, path)
    _reject_symlink_chain(base, candidate, "plan file")
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(base)
    except (OSError, ValueError) as exc:
        raise InstrumentationPlanError("plan file must be inside the workspace") from exc
    if resolved.is_symlink():
        raise InstrumentationPlanError("plan file must not be a symlink")
    raw, text = _read_text_file(resolved, maximum=MAX_PLAN_BYTES, label="plan file")
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        value = json.loads(text, object_pairs_hook=_unique_object_pairs)
    except InstrumentationPlanError:
        raise
    except (json.JSONDecodeError, RecursionError) as exc:
        raise InstrumentationPlanError(f"plan file is not valid JSON: {exc}") from exc
    return validate_plan(value, workspace=base, max_file_bytes=max_file_bytes), raw


def _validate_endpoint(
    value: Any,
    *,
    label: str,
    application_root: pathlib.Path,
    max_file_bytes: int,
) -> Mapping[str, Any]:
    endpoint = _closed_object(
        value, ("path", "symbol", "event", "anchor", "source_sha256"), label
    )
    relative = _relative_path(endpoint["path"], f"{label}.path")
    source = _inside(application_root, relative, f"{label}.path")
    if not source.is_file():
        raise InstrumentationPlanError(f"{label}.path must name a source file")
    raw, text = _read_text_file(source, maximum=max_file_bytes, label=f"{label}.path")
    digest = endpoint["source_sha256"]
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise InstrumentationPlanError(f"{label}.source_sha256 must be 64 lowercase hex")
    if hashlib.sha256(raw).hexdigest() != digest:
        raise InstrumentationPlanError(f"{label}.source_sha256 does not match current source bytes")
    _bounded_text(endpoint["symbol"], f"{label}.symbol", maximum=160)
    _bounded_text(endpoint["event"], f"{label}.event", maximum=240)
    anchor = _bounded_text(endpoint["anchor"], f"{label}.anchor", maximum=240)
    occurrences = text.count(anchor)
    if occurrences != 1:
        raise InstrumentationPlanError(
            f"{label}.anchor must occur exactly once in its source file (found {occurrences})"
        )
    return endpoint


def validate_plan(
    plan: Any,
    *,
    workspace: os.PathLike[str] | str,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> Mapping[str, Any]:
    """Validate one closed phase-1 plan against its current source files.

    Validation proves shape, file identity, and the explicit safety boundary only.  It does not
    prove endpoint semantics, grant owner confirmation, or qualify measurement overhead.
    """
    max_file_bytes = _ensure_limit("max_file_bytes", max_file_bytes, HARD_MAX_FILE_BYTES)
    root = _workspace(workspace)
    plan = _closed_object(plan, ("schema", "application", "measurement", "spans"), "plan")
    if plan["schema"] != PLAN_SCHEMA:
        raise InstrumentationPlanError(f"plan.schema must equal {PLAN_SCHEMA!r}")

    application = _closed_object(
        plan["application"], ("id", "root", "language", "topology", "build"),
        "plan.application",
    )
    _identifier(application["id"], "plan.application.id")
    app_relative = _relative_path(application["root"], "plan.application.root", allow_dot=True)
    application_root = root if str(app_relative) == "." else _inside(
        root, app_relative, "plan.application.root"
    )
    if not application_root.is_dir():
        raise InstrumentationPlanError("plan.application.root must name a directory")
    if application["language"] not in ("cpp", "python"):
        raise InstrumentationPlanError("plan.application.language must be 'cpp' or 'python'")
    if application["topology"] != "single-process":
        raise InstrumentationPlanError(
            "phase 1 does not support cross-process or distributed application topology"
        )
    build = _closed_object(application["build"], ("system", "target"),
                           "plan.application.build")
    if build["system"] not in ("cmake", "python"):
        raise InstrumentationPlanError("plan.application.build.system must be 'cmake' or 'python'")
    _identifier(build["target"], "plan.application.build.target")

    measurement = _closed_object(
        plan["measurement"],
        (
            "record_contract", "clock", "process_scope", "host_scope", "producer_model",
            "producer_count", "producer_owner", "async_handoffs", "cuda_timing",
            "cardinality", "outcome_policy", "instrumentation_control",
            "qualification_ceiling",
        ),
        "plan.measurement",
    )
    if measurement["record_contract"] != RECORD_CONTRACT:
        raise InstrumentationPlanError(f"record_contract must equal {RECORD_CONTRACT!r}")
    if measurement["clock"] != "host-monotonic":
        raise InstrumentationPlanError("phase 1 rejects mixed, wall, device, and source clocks")
    if measurement["process_scope"] != "single-process":
        raise InstrumentationPlanError("phase 1 rejects cross-process spans")
    if measurement["host_scope"] != "single-host":
        raise InstrumentationPlanError("phase 1 rejects cross-host spans")
    if measurement["producer_model"] != "single-thread" \
            or type(measurement["producer_count"]) is not int \
            or measurement["producer_count"] != 1:
        raise InstrumentationPlanError("phase 1 requires exactly one bound producer thread")
    _bounded_text(measurement["producer_owner"], "plan.measurement.producer_owner", maximum=160)
    if measurement["async_handoffs"] not in ("none", "keyed-same-process"):
        raise InstrumentationPlanError(
            "phase 1 rejects unkeyed async handoffs; propagate a stable sample ID or route review"
        )
    if measurement["cuda_timing"] != "none":
        raise InstrumentationPlanError(
            "phase 1 does not support CUDA-event/kernel timing; route it to advanced review"
        )
    if measurement["cardinality"] != "exactly-once-per-span-per-sample":
        raise InstrumentationPlanError("phase 1 requires exact per-span sample cardinality")
    if measurement["outcome_policy"] != "valid-invalid-or-dropped-per-sample":
        raise InstrumentationPlanError(
            "phase 1 requires every planned sample/span outcome to be explicit"
        )
    if measurement["instrumentation_control"] not in ("runtime-toggle", "build-toggle"):
        raise InstrumentationPlanError(
            "phase 1 requires an explicit runtime or build toggle for A/B qualification"
        )
    if measurement["qualification_ceiling"] != "experimental-until-overhead-qualified":
        raise InstrumentationPlanError(
            "a plan cannot self-promote beyond experimental before A/B overhead qualification"
        )

    spans = plan["spans"]
    if not isinstance(spans, list) or not 1 <= len(spans) <= 64:
        raise InstrumentationPlanError("plan.spans must contain between 1 and 64 spans")
    ids: set[str] = set()
    wire_ids: set[int] = set()
    for index, value in enumerate(spans):
        label = f"plan.spans[{index}]"
        span = _closed_object(
            value,
            (
                "id", "wire_id", "label", "clock", "start", "end", "correlation",
                "completion_semantics",
            ),
            label,
        )
        span_id = _identifier(span["id"], f"{label}.id")
        if span_id in ids:
            raise InstrumentationPlanError(f"duplicate span id {span_id!r}")
        ids.add(span_id)
        wire_id = span["wire_id"]
        if type(wire_id) is not int or not 1 <= wire_id <= 0xFFFFFFFF:
            raise InstrumentationPlanError(f"{label}.wire_id must be a positive uint32")
        if wire_id in wire_ids:
            raise InstrumentationPlanError(f"duplicate span wire_id {wire_id}")
        wire_ids.add(wire_id)
        _bounded_text(span["label"], f"{label}.label", maximum=120)
        if span["clock"] != "host-monotonic":
            raise InstrumentationPlanError(f"{label}.clock would create a mixed-clock plan")
        start = _validate_endpoint(
            span["start"], label=f"{label}.start", application_root=application_root,
            max_file_bytes=max_file_bytes,
        )
        end = _validate_endpoint(
            span["end"], label=f"{label}.end", application_root=application_root,
            max_file_bytes=max_file_bytes,
        )
        if span["correlation"] not in ("none", "sample-id"):
            raise InstrumentationPlanError(
                f"{label}.correlation must be 'none' or the explicit 'sample-id' contract"
            )
        distinct_endpoint = (start["path"], start["symbol"]) != (end["path"], end["symbol"])
        if distinct_endpoint and span["correlation"] != "sample-id":
            raise InstrumentationPlanError(
                f"{label} crosses code endpoints without a stable sample-id correlation"
            )
        if span["completion_semantics"] not in (
                "host-event", "host-visible-after-explicit-sync"):
            raise InstrumentationPlanError(
                f"{label}.completion_semantics is unsupported; enqueue is not completion"
            )
    return plan


def validate_plan_file(
    path: os.PathLike[str] | str,
    *,
    workspace: os.PathLike[str] | str,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> Mapping[str, Any]:
    return validate_plan_snapshot(
        path, workspace=workspace, max_file_bytes=max_file_bytes,
    )[0]


def _language(path: pathlib.Path) -> str:
    if path.name == "CMakeLists.txt":
        return "cmake"
    return _LANGUAGE_BY_SUFFIX.get(path.suffix.lower(), "text")


def _evidence(line: str) -> str:
    return " ".join(line.strip().split())[:160]


def _inventory_relative_path(value: str, label: str) -> pathlib.PurePosixPath:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InstrumentationPlanError(f"{label} is not UTF-8") from exc
    if len(encoded) > MAX_INVENTORY_PATH_BYTES:
        raise InstrumentationPlanError(
            f"{label} exceeds the {MAX_INVENTORY_PATH_BYTES}-byte path limit"
        )
    return _relative_path(value, label)


def _run_git_bounded(
    base: pathlib.Path,
    arguments: list[str],
    *,
    maximum: int,
    label: str,
) -> tuple[int, bytes]:
    """Run one read-only Git query without accepting unbounded command output."""
    command = [
        "git", "-c", "core.quotepath=false", "-c", "core.fsmonitor=false",
        "-C", os.fspath(base), *arguments,
    ]
    environment = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")
    }
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    environment["LC_ALL"] = "C"
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=environment,
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise InstrumentationPlanError(f"cannot start Git for {label}: {exc}") from exc

    assert process.stdout is not None
    timed_out = threading.Event()

    def terminate_on_timeout() -> None:
        timed_out.set()
        try:
            process.kill()
        except OSError:
            pass

    timer = threading.Timer(GIT_LISTING_TIMEOUT_SECONDS, terminate_on_timeout)
    timer.daemon = True
    timer.start()
    try:
        output = process.stdout.read(maximum + 1)
        if len(output) > maximum:
            try:
                process.kill()
            except OSError:
                pass
            process.wait()
            raise InstrumentationPlanError(
                f"{label} exceeds the {maximum}-byte Git output limit"
            )
        return_code = process.wait()
    finally:
        timer.cancel()
        process.stdout.close()
    if timed_out.is_set():
        raise InstrumentationPlanError(
            f"{label} exceeded the {GIT_LISTING_TIMEOUT_SECONDS}-second Git timeout"
        )
    return return_code, output


def _has_git_marker(base: pathlib.Path) -> bool:
    """Conservatively identify metadata when Git itself cannot inspect the worktree."""
    for directory in (base, *base.parents):
        marker = directory / ".git"
        try:
            if marker.is_symlink() or marker.exists():
                return True
        except OSError:
            return True
    return False


def _git_inventory_paths(
    base: pathlib.Path,
    source_root: pathlib.Path,
    *,
    max_files: int,
) -> tuple[list[pathlib.Path] | None, str]:
    """Select tracked and non-ignored untracked files, or request the safe walk fallback."""
    try:
        return_code, probe_output = _run_git_bounded(
            base,
            ["rev-parse", "--is-inside-work-tree"],
            maximum=4096,
            label="Git worktree probe",
        )
    except FileNotFoundError as exc:
        if _has_git_marker(base):
            raise InstrumentationPlanError(
                "workspace has Git metadata but the Git executable is unavailable"
            ) from exc
        return None, "bounded-walk-non-git"
    if return_code != 0 or probe_output.strip() != b"true":
        if _has_git_marker(base):
            detail = probe_output.decode("utf-8", errors="replace").strip()[:240]
            suffix = f": {detail}" if detail else ""
            raise InstrumentationPlanError(f"Git cannot inspect this workspace{suffix}")
        return None, "bounded-walk-non-git"

    try:
        root_relative = source_root.relative_to(base).as_posix() or "."
    except ValueError as exc:  # defended earlier; retain a fail-closed boundary here
        raise InstrumentationPlanError("inventory root escapes the Git workspace") from exc
    listing_limit = min(
        HARD_MAX_GIT_LISTING_BYTES,
        max(4096, max_files * (MAX_INVENTORY_PATH_BYTES + 1)),
    )
    return_code, output = _run_git_bounded(
        base,
        [
            "--literal-pathspecs", "ls-files", "--cached", "--others",
            "--exclude-standard", "-z", "--", root_relative,
        ],
        maximum=listing_limit,
        label="Git inventory listing",
    )
    if return_code != 0:
        detail = output.decode("utf-8", errors="replace").strip()[:240]
        suffix = f": {detail}" if detail else ""
        raise InstrumentationPlanError(f"Git inventory listing failed{suffix}")
    if output and not output.endswith(b"\0"):
        raise InstrumentationPlanError("Git inventory listing is not NUL terminated")

    discovered: list[pathlib.Path] = []
    seen: set[str] = set()
    for raw_path in output.split(b"\0")[:-1] if output else ():
        if not raw_path:
            raise InstrumentationPlanError("Git inventory listing contains an empty path")
        if len(raw_path) > MAX_INVENTORY_PATH_BYTES:
            raise InstrumentationPlanError(
                f"Git inventory path exceeds {MAX_INVENTORY_PATH_BYTES} bytes"
            )
        try:
            listed = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InstrumentationPlanError("Git inventory path is not UTF-8") from exc
        _inventory_relative_path(listed, f"Git inventory path {listed!r}")
        if listed in seen:
            raise InstrumentationPlanError(f"Git inventory path is duplicated: {listed}")
        seen.add(listed)
        child = base / pathlib.PurePosixPath(listed)
        try:
            relative = child.relative_to(source_root).as_posix()
        except ValueError as exc:
            raise InstrumentationPlanError(
                f"Git inventory path escapes the requested root: {listed}"
            ) from exc
        _inventory_relative_path(relative, f"inventory path {relative!r}")
        _reject_symlink_chain(source_root, child, f"inventory path {relative!r}")
        if child.is_symlink():
            raise InstrumentationPlanError(f"inventory rejects symlink {relative}")
        try:
            mode = child.stat().st_mode
        except OSError as exc:
            raise InstrumentationPlanError(f"inventory cannot inspect {relative}: {exc}") from exc
        if not stat.S_ISREG(mode):
            raise InstrumentationPlanError(f"inventory rejects non-regular file {relative}")
        discovered.append(child)
        if len(discovered) > max_files:
            raise InstrumentationPlanError(f"inventory exceeds the {max_files}-file limit")
    return discovered, "git-tracked-and-nonignored-untracked"


def _walk_inventory_paths(
    source_root: pathlib.Path,
    *,
    max_files: int,
) -> list[pathlib.Path]:
    """Conservative non-Git fallback with the original fail-closed walk semantics."""
    discovered: list[pathlib.Path] = []
    for directory, names, filenames in os.walk(source_root, topdown=True, followlinks=False):
        directory_path = pathlib.Path(directory)
        safe_names = []
        for name in sorted(names):
            child = directory_path / name
            if child.is_symlink():
                raise InstrumentationPlanError(
                    f"inventory rejects symlink {child.relative_to(source_root).as_posix()}"
                )
            if name not in _IGNORED_DIRECTORIES:
                safe_names.append(name)
        names[:] = safe_names
        for name in sorted(filenames):
            child = directory_path / name
            relative = child.relative_to(source_root).as_posix()
            _inventory_relative_path(relative, f"inventory path {relative!r}")
            if child.is_symlink():
                raise InstrumentationPlanError(f"inventory rejects symlink {relative}")
            try:
                mode = child.stat().st_mode
            except OSError as exc:
                raise InstrumentationPlanError(f"inventory cannot inspect {relative}: {exc}") from exc
            if not stat.S_ISREG(mode):
                raise InstrumentationPlanError(f"inventory rejects non-regular file {relative}")
            discovered.append(child)
            if len(discovered) > max_files:
                raise InstrumentationPlanError(
                    f"inventory exceeds the {max_files}-file limit"
                )
    return discovered


def inventory_tree(
    root: os.PathLike[str] | str,
    *,
    workspace: os.PathLike[str] | str,
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_signals: int = DEFAULT_MAX_SIGNALS,
) -> Mapping[str, Any]:
    """Return a deterministic, read-only inventory of one bounded text-only source tree."""
    max_files = _ensure_limit("max_files", max_files, HARD_MAX_FILES)
    max_total_bytes = _ensure_limit("max_total_bytes", max_total_bytes, HARD_MAX_TOTAL_BYTES)
    max_file_bytes = _ensure_limit("max_file_bytes", max_file_bytes, HARD_MAX_FILE_BYTES)
    max_signals = _ensure_limit("max_signals", max_signals, HARD_MAX_SIGNALS)
    base = _workspace(workspace)
    candidate = _workspace_candidate(base, workspace, root)
    if candidate.is_symlink():
        raise InstrumentationPlanError("inventory root must not be a symlink")
    _reject_symlink_chain(base, candidate, "inventory root")
    try:
        source_root = candidate.resolve(strict=True)
        logical_root = source_root.relative_to(base).as_posix() or "."
    except (OSError, ValueError) as exc:
        raise InstrumentationPlanError("inventory root must be an existing workspace directory") from exc
    if not source_root.is_dir():
        raise InstrumentationPlanError("inventory root must be a directory")

    discovered, selection_mode = _git_inventory_paths(
        base, source_root, max_files=max_files,
    )
    if discovered is None:
        discovered = _walk_inventory_paths(source_root, max_files=max_files)

    files = []
    total_bytes = 0
    signal_count = 0
    review_flags = []
    seen_clocks: set[str] = set()
    for path in sorted(discovered, key=lambda item: item.relative_to(source_root).as_posix()):
        relative = path.relative_to(source_root).as_posix()
        raw, text = _read_text_file(path, maximum=max_file_bytes, label=relative)
        total_bytes += len(raw)
        if total_bytes > max_total_bytes:
            raise InstrumentationPlanError(
                f"inventory exceeds the {max_total_bytes}-byte aggregate limit"
            )
        signals = []
        for line_number, line in enumerate(text.splitlines(), 1):
            for kind, pattern, review_class in _SIGNALS:
                if not pattern.search(line):
                    continue
                signal_count += 1
                if signal_count > max_signals:
                    raise InstrumentationPlanError(
                        f"inventory exceeds the {max_signals}-signal limit"
                    )
                item = {"kind": kind, "line": line_number, "evidence": _evidence(line)}
                signals.append(item)
                if kind.startswith("clock-"):
                    seen_clocks.add(kind)
                if review_class:
                    review_flags.append({"class": review_class, "path": relative, **item})
        files.append({
            "path": relative,
            "language": _language(path),
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "signals": signals,
        })

    review_classes = {item["class"] for item in review_flags}
    if {"clock-monotonic", "clock-wall"} <= seen_clocks:
        review_classes.add("mixed-clock")
    return {
        "schema": INVENTORY_SCHEMA,
        "root": logical_root,
        "limits": {
            "max_files": max_files,
            "max_total_bytes": max_total_bytes,
            "max_file_bytes": max_file_bytes,
            "max_signals": max_signals,
            "max_path_bytes": MAX_INVENTORY_PATH_BYTES,
            "ignored_directories": sorted(_IGNORED_DIRECTORIES),
            "selection_mode": selection_mode,
        },
        "summary": {
            "file_count": len(files),
            "total_bytes": total_bytes,
            "signal_count": signal_count,
            "review_required": sorted(review_classes),
        },
        "review_flags": review_flags,
        "files": files,
    }


def _print_error(exc: Exception) -> int:
    print(f"instrumentation plan error: {exc}", file=sys.stderr)
    return 2


def inventory_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only bounded application source inventory")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--root", required=True)
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-total-bytes", type=int, default=DEFAULT_MAX_TOTAL_BYTES)
    parser.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES)
    parser.add_argument("--max-signals", type=int, default=DEFAULT_MAX_SIGNALS)
    args = parser.parse_args(argv)
    try:
        result = inventory_tree(
            args.root,
            workspace=args.workspace,
            max_files=args.max_files,
            max_total_bytes=args.max_total_bytes,
            max_file_bytes=args.max_file_bytes,
            max_signals=args.max_signals,
        )
    except (InstrumentationPlanError, OSError) as exc:
        return _print_error(exc)
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def validate_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate one closed instrumentation plan")
    parser.add_argument("plan")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES)
    parser.add_argument("--print-normalized", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = validate_plan_file(
            args.plan, workspace=args.workspace, max_file_bytes=args.max_file_bytes
        )
    except (InstrumentationPlanError, OSError) as exc:
        return _print_error(exc)
    if args.print_normalized:
        json.dump(result, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print(f"valid {PLAN_SCHEMA}: {result['application']['id']} ({len(result['spans'])} span(s))")
    return 0
