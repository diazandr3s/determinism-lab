"""Determinism Lab benchmarking — registered experiments, fixed-N capture, driver loop.

The live dashboard answers "what is this machine doing right now". This module answers the other
question: "what does this configuration measure, reproducibly, so I can put it in a table next to
another one". Those are different jobs and they want different sampling.

Three pieces:

  Capture   accumulates a FIXED number of samples from one run, after a settle window, for every
            span the run produces. Pure accumulator, fed from the aggregator's reader thread.
  Registry  the list of experiments the user has registered (a full config + repeats + label),
            and the results collected so far. Persisted, so a matrix survives an aggregator
            restart and results are never only in a browser tab.
  Driver    the loop: launch a point, wait for it to actually be live, capture, next.

Why capture separately instead of reading the live window: the live deques are a sliding window
sized for charting, they start after a 3 s display warmup rather than a measurement settle, and
they keep moving while you read them. A benchmark sample set has to be a closed set of n samples
taken from a known window of one known run, or "n=2000, p99=x" does not mean anything.
"""

import copy
import csv
import hashlib
import io
import json
import math
import os
import re
import struct
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from labctl import catalog as descriptor_catalog  # noqa: E402
from labctl import metrics_wire  # noqa: E402
from labctl.request_schema import (  # noqa: E402
    canonicalize_run_request,
    validate_benchmark_label,
)
from labctl.scheduling import scheduling_from_request  # noqa: E402
from labctl.source_validation import (  # noqa: E402
    PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
    PHYSICAL_SOURCE_POLICY,
    PHYSICAL_SOURCE_POLICY_VERSION,
    RESULT_QUALIFICATION_POLICY_VERSION,
    canonical_sha256,
    readiness_environment_sha256,
    synthetic_smoke_ready,
)
from labctl.graphics_attestation import (  # noqa: E402
    GRAPHICS_ATTESTATION_SCHEMA,
    GRAPHICS_ATTESTATION_SOURCES,
    GRAPHICS_OBSERVATION_MAX_AGE,
    GRAPHICS_POST_OBSERVATION_TIMEOUT,
    verified_graphics_attestation_error,
)

# ---------------------------------------------------------------------------------------------
# Sampling policy. These are the two numbers that decide whether a result is defensible, so they
# are named, explained and in one place rather than sprinkled through the driver.

# Percentile estimates need roughly n >= 10/(1-p) samples before the quoted quantile stops being
# dominated by which particular frames happened to be slow: 1000 for p99, 10000 for p99.9. 2000 is
# 2x the p99 requirement -- p99 is then the 20th worst sample, not the 2nd -- and at 60 fps it
# costs ~33 s per point, which keeps a 16-point matrix inside 15 minutes. It is deliberately NOT
# enough for p99.9, and nothing here reports p99.9.
DEFAULT_SAMPLES = 2000

# Discard window at the start of every run. MEASURED rather than guessed: settle_profile.py
# buckets a 10-minute run by elapsed time and prints the opening buckets in MADs from steady
# state. The transient is confined to the first ~2 s -- first-frame CUDA/TensorRT init, Holoviz
# warmup, GPU clock ramp -- and everything after that is stationary. 10 s is 5x that, which buys
# margin for the near-budget and over-budget configurations, where the pipeline takes longer to
# reach whatever queue depth it settles at and where the transient was not separately measured.
#
# An earlier proposal here was 30 s, from intuition. It was wrong by more than 10x, and the only
# reason we know is that it got measured. If you change this, measure it again.
SETTLE_SECONDS = 10.0

# Fixed overhead plus two nominal sample windows. This remains bounded by the public sample/FPS
# ranges, but unlike a fixed 240 s it does not accept a low-FPS or 50k request that is impossible
# to complete even at perfect throughput. The second window is admission/drop headroom.
CAPTURE_TIMEOUT = 240.0


def capture_timeout_seconds(samples, fps):
    try:
        count, rate = int(samples), float(fps)
    except (TypeError, ValueError):
        return CAPTURE_TIMEOUT
    if count <= 0 or not math.isfinite(rate) or rate <= 0:
        return CAPTURE_TIMEOUT
    return CAPTURE_TIMEOUT + 2.0 * count / rate


def csv_safe_cell(value):
    """Neutralize spreadsheet formulas without changing canonical JSON/result values."""
    if not isinstance(value, str) or not value:
        return value
    candidate = value.lstrip(" ")
    if candidate and candidate[0] in "=+-@\t\r\n":
        return "'" + value
    return value

# How long to wait for a launched point to actually start producing data. A cold start on a
# sensor-bridge host does an FPGA reset and PTP re-convergence, which is the slow case.
LAUNCH_TIMEOUT_WARM = 150.0
LAUNCH_TIMEOUT_COLD = 300.0

# The camera runs at 60 fps, so a frame's whole host-side path (arrival -> result ready) has this
# long before the next frame arrives. Used only to report a miss percentage; it is not enforced.
FRAME_BUDGET_MS = 1000.0 / 60.0  # legacy/default only; every real run derives this from FPS

SPAN_METRICS = descriptor_catalog.span_metrics()
SPANS = tuple(metric["state_field"] for metric in SPAN_METRICS)
SPAN_AGGREGATIONS = {
    metric["state_field"]: tuple(metric["aggregations"]) for metric in SPAN_METRICS
}

# Bumped when the MEANING of a stored label changes, so a persisted queue can be migrated rather
# than silently reinterpreted. v2: the device name is no longer part of the label -- the UI adds it
# from the registry when it draws the table, which is what makes a rename relabel old rows.
LABEL_VERSION = 2
STORE_SCHEMA_VERSION = 2
QUALIFICATION_POLICY_VERSION = RESULT_QUALIFICATION_POLICY_VERSION
MIN_P99_SAMPLES = 1000
MAX_BUNDLE_RAW_FILE_BYTES = 32 * 1024 * 1024
MAX_RUNTIME_LOG_BYTES = 32 * 1024 * 1024
MAX_RUNTIME_COMMAND_BYTES = 64 * 1024
MAX_BUNDLE_MEMBER_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
# Keep enough room for summaries, readiness evidence, the manifest, and checksum helpers while
# raw members are copied under the Bench lock.  The exact aggregate is checked again after every
# generated member exists, but this early bound prevents a crafted result store from first
# retaining nearly the entire archive allowance as raw byte strings.
RESULT_BUNDLE_METADATA_RESERVE_BYTES = 16 * 1024 * 1024
STATUS_POINT_MAX_CHARS = 256
STATUS_MESSAGE_MAX_CHARS = 512
PHYSICAL_SOURCE_MIN_REPEATS = 3
PHYSICAL_SOURCE_MIN_SAMPLES = 2000
PHYSICAL_CAPTURE_FIELDS = (
    "spans", "gaps", "budget_ms", "deadline_miss_pct", "seconds",
    "samples_target", "ai_samples_required", "ai_coverage_pct",
    "ai_admission_drops", "ai_input_attempts", "ai_admission_drop_pct",
    "ai_acceptance_pct", "ai_admission_window", "ai_cumulative_drops_start",
    "ai_cumulative_drops_end", "ai_evidence_prefix_records", "sample_window",
    "short", "aborted", "metric_diagnostics",
)
METRIC_BY_ID = {metric["id"]: metric for metric in SPAN_METRICS}
METRIC_BY_FIELD = {metric["state_field"]: metric for metric in SPAN_METRICS}

DIAGNOSTIC_REASONS = {
    "negative_source_to_memory": (
        "t1 precedes t0, so the source-to-memory timestamp observation is incoherent"),
    "negative_post_receiver_segment": (
        "tm exceeds t1 (negative t1−tm segment), so the HSB timestamp split is incoherent"),
    "negative_sensor_readout": (
        "tm precedes t0, so the same-clock sensor-readout duration is incoherent"),
    "missing_split_timestamp": (
        "tm is absent, so the source-to-memory observation cannot be decomposed"),
    "cross_clock_source_after_receiver": (
        "HSB t0 exceeds host t1; this sign is possible across FPGA and host clock domains and "
        "is retained as clock-alignment evidence, not structural invalidity"),
    "cross_clock_metadata_after_receiver": (
        "HSB tm exceeds host t1; this sign is possible across FPGA and host clock domains and "
        "is retained as clock-alignment evidence, not structural invalidity"),
}


def _positive_number(value):
    try:
        number = float(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def _integer(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def run_fps(state, request=None):
    """Actual FPS from the effective manifest, with an explicit legacy fallback.

    The sidecar is authoritative. The request fallback keeps historical/unit-test integrations
    useful, but rows record that they were not verified rather than presenting it as measured.
    """
    state, request = state or {}, request or {}
    manifest = state.get("effective_config") or state.get("manifest") or {}
    fps = _positive_number(manifest.get("fps")) or _positive_number(state.get("fps"))
    if fps:
        return fps
    source = request.get("source")
    if source == "v4l2":
        return _positive_number(request.get("video_fps")) or 30.0
    if source == "sim":
        return _positive_number(request.get("sim_fps")) or 60.0
    return 60.0


def run_budget_ms(state, request=None):
    manifest = ((state or {}).get("effective_config")
                or (state or {}).get("manifest") or {})
    return (_positive_number(manifest.get("deadline_ms"))
            or (1000.0 / run_fps(state, request)))


def effective_mismatches(request, state):
    """Material request/effective differences that make a benchmark row invalid."""
    request = canonicalize_run_request(request or {})
    if "manifest_status" not in (state or {}):
        return []  # embedding/test without collector's manifest contract
    if state.get("manifest_status") != "verified":
        return [state.get("manifest_error") or "effective run manifest is not verified"]
    m = state.get("effective_config") or {}
    mismatches = []

    def compare(label, wanted, actual):
        if wanted is not None and wanted != actual:
            mismatches.append(f"{label}: requested {wanted!r}, effective {actual!r}")

    source_map = {"roce": "hsb", "v4l2": "v4l2", "sim": "sim"}
    compare("source", source_map.get(request.get("source")), m.get("effective_source"))
    requested_app = request.get("application_id")
    if not requested_app:
        try:
            requested_app = descriptor_catalog.application_id_for_topology(
                bool(request.get("distributed")))
        except ValueError as exc:
            mismatches.append(str(exc))
    try:
        requested_topology = descriptor_catalog.sidecar_topology(requested_app)
    except ValueError as exc:
        mismatches.append(str(exc))
        requested_topology = None
    compare("topology", requested_topology, m.get("topology"))
    compare("application", requested_app, m.get("application_id"))
    compare("load", bool(request.get("load") or request.get("show_depth")), m.get("load"))
    compare("camera viewer", bool(request.get("show_camera")), m.get("show_camera"))
    compare("depth viewer", bool(request.get("show_depth")), m.get("show_depth"))
    requested_mps = bool(request.get("mps"))
    compare("CUDA MPS request", requested_mps, m.get("cuda_mps_requested"))
    compare("CUDA MPS activation", requested_mps, m.get("cuda_mps_active"))
    if request.get("source") == "roce":
        wanted_transport = request.get("transport")
        if wanted_transport and wanted_transport != "auto":
            compare("transport", wanted_transport, m.get("transport"))
        for key, label in (("exposure", "exposure"), ("analog_gain", "analog gain")):
            if request.get(key) is not None:
                compare(label, _integer(request[key]), m.get(key))
    if request.get("source") == "sim":
        compare("synthetic transport", request.get("sim_transport"), m.get("sim_transport"))
        requested_width = (_integer(request["sim_width"])
                           if request.get("sim_width") is not None else None)
        requested_height = (_integer(request["sim_height"])
                            if request.get("sim_height") is not None else None)
        compare("synthetic width", requested_width, m.get("width"))
        requested_bytes = (_integer(request["sim_bytes"])
                           if request.get("sim_bytes") is not None else None)
        if requested_bytes and requested_bytes > 0:
            row_width = requested_width or _integer(m.get("width"))
            if row_width and row_width > 0:
                row_bytes = row_width * 4
                achieved_height = max(1, -(-requested_bytes // row_bytes))
                compare("synthetic achieved height", achieved_height, m.get("height"))
                compare("synthetic achieved payload bytes", row_width * achieved_height * 4,
                        _integer(m.get("width")) * _integer(m.get("height")) * 4
                        if _integer(m.get("width")) and _integer(m.get("height")) else None)
        else:
            compare("synthetic height", requested_height, m.get("height"))
        effective_sim_transport = m.get("sim_transport") or request.get("sim_transport")
        if request.get("sim_chunk") is not None and effective_sim_transport in ("udp", "tcp"):
            requested_chunk = _integer(request["sim_chunk"])
            frame_width, frame_height = _integer(m.get("width")), _integer(m.get("height"))
            frame_bytes = (frame_width * frame_height * 4
                           if frame_width and frame_height else None)
            # 0 or a request at/above the payload means one whole-frame write. UDP then applies
            # its protocol ceiling; TCP keeps the full frame. Mirror synthetic_contract.hpp.
            if frame_bytes and (requested_chunk <= 0 or requested_chunk >= frame_bytes):
                requested_chunk = frame_bytes
            if effective_sim_transport == "udp":
                requested_chunk = min(requested_chunk, 65467)
            compare("synthetic chunk", requested_chunk, m.get("sim_chunk"))
        compare("synthetic FPS", _positive_number(request.get("sim_fps")),
                _positive_number(m.get("fps")))
    elif request.get("source") == "v4l2":
        compare("video FPS", _positive_number(request.get("video_fps")),
                _positive_number(m.get("fps")))
        compare("video width", request.get("video_width"), m.get("width"))
        compare("video height", request.get("video_height"), m.get("height"))
        compare("video format", request.get("video_format"), m.get("video_format"))
    if request.get("kernel") is not None:
        compare("kernel", request.get("kernel"), m.get("kernel"))
    if request.get("kernel") == "nbody" and request.get("bodies") is not None:
        compare("N-body size", _integer(request["bodies"]), m.get("bodies"))
    if request.get("ai_size") is not None and bool(request.get("load") or request.get("show_depth")):
        compare("AI input size", _integer(request["ai_size"]), m.get("ai_input_size"))
    if bool(request.get("load") or request.get("show_depth")):
        compare("AI model", request.get("ai_model") or descriptor_catalog.default_ai_model_id(),
                m.get("ai_model"))
    requested_gain = request.get("digital_gain", request.get("hsb_digital_gain"))
    if request.get("source") == "roce" and requested_gain is not None:
        compare("digital gain", _integer(requested_gain), m.get("digital_gain"))
    requested_knobs = {x for x in str(request.get("knobs") or "").split(",") if x}
    effective_bits = m.get("knobs_effective")
    if effective_bits is not None:
        effective_knobs = {k for k, bit in metrics_wire.KNOB_BITS.items()
                           if int(effective_bits) & bit and k != "load"}
        if requested_knobs != effective_knobs:
            mismatches.append("knobs: requested %s, effective %s" %
                              (sorted(requested_knobs), sorted(effective_knobs)))
    if "k3" in requested_knobs and request.get("critical_sms") is not None:
        requested_critical_sms = _integer(request["critical_sms"])
        compare("critical Green Context SMs", requested_critical_sms, m.get("critical_sms"))
        if _integer(m.get("load_sms")) is not None and _integer(m.get("load_sms")) <= 0:
            mismatches.append("load Green Context SMs: effective allocation is not positive")
    if "scheduling" in request:
        try:
            application_id = m.get("application_id") or request.get("application_id")
            application = descriptor_catalog.application_descriptor(application_id)
            requested_scheduling = scheduling_from_request(
                request, allowed_roles=application.get("scheduling_roles") or ())
        except ValueError as exc:
            mismatches.append(f"scheduling request: {exc}")
        else:
            compare("scheduling request publication", requested_scheduling,
                    m.get("scheduling_requested"))
            expected_flow_gaps = [
                f"{name} branch-flow runtime counters are not yet observable"
                for name, flow in requested_scheduling["branch_flow"].items()
                if flow != {"mode": "backpressure", "capacity": 1}
            ]
            diagnostic_flow_only = (
                bool(expected_flow_gaps)
                and m.get("runtime_attestation_status") == "diagnostic"
                and m.get("runtime_attestation_differences") == expected_flow_gaps
                and m.get("scheduling_effective") is None
            )
            if not diagnostic_flow_only:
                compare("runtime scheduling attestation", "verified",
                        m.get("runtime_attestation_status"))
                compare("runtime scheduling effective state", requested_scheduling,
                        m.get("scheduling_effective"))
    return mismatches


def _atomic_write(path, text_or_bytes):
    """Durable write-then-rename used by all benchmark state/artifacts."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass  # Windows and externally managed directories may not expose POSIX modes.
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    binary = isinstance(text_or_bytes, (bytes, bytearray))
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb" if binary else "w",
                       encoding=None if binary else "utf-8") as fh:
            fd = None
            fh.write(text_or_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except Exception:
        if fd is not None:
            os.close(fd)
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def summarize(vals, aggregations=None):
    """Percentile summary of a sample set. The single percentile implementation in this server."""
    if not vals:
        return {}
    s = sorted(vals)
    n = len(s)
    mean = sum(s) / n
    var = sum((x - mean) ** 2 for x in s) / n
    # Conventional nearest-rank: rank=ceil(p*n), converted to a zero-based index. No
    # interpolation: every reported percentile is an actually observed sample.
    q = lambda p: s[min(n - 1, max(0, math.ceil(p * n) - 1))]
    calculated = {
        "n": n, "min": round(s[0], 3), "mean": round(mean, 3), "p50": round(q(0.50), 3),
        "p90": round(q(0.90), 3), "p99": round(q(0.99), 3), "max": round(s[-1], 3),
        "std": round(var ** 0.5, 3), "abs_jitter": round(s[-1] - s[0], 3),
    }
    if aggregations is None:
        return calculated
    wanted = {"n", *aggregations}
    return {key: value for key, value in calculated.items() if key in wanted}


def timestamp_diagnostics(t0, t1, tm, effective_source=None):
    """Return record-level timestamp incoherences without pretending cross-clock spans are time."""
    diagnostics = []
    if t0 > 0 and t1 < t0:
        diagnostics.append("cross_clock_source_after_receiver" if effective_source == "hsb"
                           else "negative_source_to_memory")
    if t0 > 0 and tm > 0 and tm < t0:
        diagnostics.append("negative_sensor_readout")
    if t0 > 0 and tm > 0 and tm > t1:
        diagnostics.append("cross_clock_metadata_after_receiver" if effective_source == "hsb"
                           else "negative_post_receiver_segment")
    if t0 > 0 and tm == 0 and effective_source == "hsb":
        diagnostics.append("missing_split_timestamp")
    return diagnostics


def _result_outcome(row):
    """Return the additive lifecycle outcome, including deterministic legacy fallback."""
    outcome = row.get("outcome")
    if outcome in {"complete", "failed", "aborted"}:
        return outcome
    if row.get("aborted") == "stopped by user":
        return "aborted"
    return "failed" if row.get("aborted") else "complete"


def _environment_reasons(row):
    """Return row-wide invalid and experimental reasons shared by every measured metric."""
    invalid = []
    experimental = []
    attestation = row.get("graphics_attestation")
    graphics_error = verified_graphics_attestation_error(row)
    if graphics_error:
        invalid.append(graphics_error)
    if row.get("manifest_status") != "verified":
        invalid.append("effective sidecar provenance is not verified")
    if row.get("aborted"):
        invalid.append(str(row["aborted"]))
    if row.get("short"):
        invalid.append("one or more required fixed-N sample sets are short")
    gaps = row.get("gaps", 0)
    if type(gaps) is not int or gaps < 0:
        invalid.append("critical frame-gap evidence is missing or malformed")
    elif gaps > 0:
        invalid.append(
            f"critical capture contains {gaps} missing frame index"
            f"{'es' if gaps != 1 else ''}; survivor-only latency is selection-biased"
        )
    requested = row.get("requested_config") or row.get("config") or {}
    requested = canonicalize_run_request(requested)
    if requested.get("load") or requested.get("show_depth"):
        have = ((row.get("spans") or {}).get("ai") or {}).get("n") or 0
        need = int(row.get("samples_target") or 0)
        if have < need:
            invalid.append(f"requested AI workload has {have}/{need} samples")
        if row.get("ai_admission_drops") is None:
            invalid.append("requested AI workload has no cumulative admission-drop evidence")
    activation_roles = (row.get("activation") or {}).get("roles") or {}
    for field, role in (("show_camera", "camera_viewer"),
                        ("show_depth", "depth_viewer")):
        if requested.get(field) and activation_roles.get(role) != "ready":
            invalid.append(
                f"requested {role.replace('_', ' ')} activation is "
                f"{activation_roles.get(role) or 'unknown'}"
            )
    readiness = row.get("readiness") or {}
    if readiness.get("status") != "ready":
        experimental.append(f"device readiness is {readiness.get('status') or 'unknown'}")
    clocks = row.get("clocks") or {}
    if clocks.get("locked") is not True or clocks.get("evidence_status") != "verified":
        experimental.append("measurement GPU clocks were not verified locked")
    effective = row.get("effective_config") or {}
    if row.get("sample_window") != "post-settle-role-fixed-n":
        invalid.append(
            "capture did not use the canonical post-settle, role-fixed-N quiet sample window"
        )
    # `--no-result-sync` is a legitimate diagnostic/A-B mode, so the sidecar may truthfully
    # contain false and remain structurally verified.  It is never comparison evidence: t2 then
    # marks downstream dispatch observation rather than a synchronized critical result.  Reject
    # the complete row so no other metric from that changed execution contract is promoted.
    if effective.get("result_sync") is not True:
        invalid.append("critical result synchronization was not active")

    # A current readiness graph is an allow-list for the exact artifacts and measurement GPU.
    # Merely carrying well-formed hashes in the sidecar is insufficient: an older image/binary,
    # a different engine, or a different GPU can otherwise inherit another onboarding run's
    # `ready` status.  These are row-invalidating identity conflicts, not experimental factors.
    def require_equal(label, observed, expected):
        if not expected:
            invalid.append(f"readiness has no verified {label} identity")
        elif observed != expected:
            invalid.append(
                f"effective {label} identity does not match current device readiness"
            )

    image_identity = readiness.get("image_identity") or {}
    observed_image = effective.get("image_digest") or effective.get("image_id")
    require_equal("image", observed_image, image_identity.get("image_id"))
    deployment = readiness.get("deployment_identity") or {}
    require_equal(
        "deployment manifest",
        effective.get("deployment_manifest_sha256"),
        deployment.get("content_manifest_sha256"),
    )
    require_equal("Git revision", effective.get("git_revision"), deployment.get("git_revision"))
    topology_key = {
        "single": "single_process", "distributed": "distributed",
    }.get(effective.get("topology"))
    expected_binary = (readiness.get("application_identities") or {}).get(topology_key or "")
    require_equal("application binary", effective.get("binary_sha256"), expected_binary)

    expected_gpu_target = {"igpu": 1, "dgpu": 2}.get(readiness.get("image_mode"))
    if expected_gpu_target is None:
        invalid.append("readiness has no verified GPU target mode")
    elif effective.get("gpu_target") != expected_gpu_target:
        invalid.append("effective GPU target does not match current device readiness")
    if clocks.get("locked") is True and clocks.get("evidence_status") == "verified":
        row_clock_attestation = clocks.get("attestation") or {}
        current_clock_attestation = readiness.get("clock_lock_attestation") or {}
        require_equal(
            "measurement GPU",
            effective.get("gpu_uuid"),
            row_clock_attestation.get("gpu_uuid"),
        )
        require_equal(
            "current clock-lock GPU",
            effective.get("gpu_uuid"),
            current_clock_attestation.get("gpu_uuid"),
        )
        # Bind the complete stable lock contract, while deliberately excluding boot/time evidence:
        # the service can correctly reapply the same reviewed profile after a reboot.
        for label, row_field, current_field in (
            ("clock-lock backend", "backend", "backend"),
            ("clock-lock profile", "profile", "profile"),
            ("clock-lock GPU index", "gpu_index", "nvsmi_index"),
            ("clock-lock SM target", "target_sm_mhz", "target_sm_mhz"),
            ("clock-lock memory target", "target_mem_mhz", "target_mem_mhz"),
        ):
            if current_field not in current_clock_attestation:
                invalid.append(f"readiness has no verified {label} identity")
            elif row_field not in row_clock_attestation:
                invalid.append(f"capture has no verified {label} identity")
            elif (row_clock_attestation.get(row_field)
                  != current_clock_attestation.get(current_field)):
                invalid.append(
                    f"effective {label} identity does not match current device readiness"
                )

    if effective.get("load"):
        model = effective.get("ai_model")
        expected_engine = (readiness.get("engine_identities") or {}).get(model) or {}
        require_equal("AI engine path", effective.get("engine_path"), expected_engine.get("path"))
        require_equal(
            "AI engine hash", effective.get("engine_sha256"),
            expected_engine.get("engine_sha256"),
        )
    if effective.get("git_dirty") is not False:
        experimental.append("deployment Git state was dirty or unavailable")
    if "scheduling" in requested:
        attestation_status = effective.get("runtime_attestation_status")
        differences = effective.get("runtime_attestation_differences")
        if attestation_status != "verified":
            experimental.append("Experimental — runtime request not fully effective")
            if isinstance(differences, list):
                experimental.extend(str(item) for item in differences if item)
            elif differences:
                experimental.append(str(differences))
    return list(dict.fromkeys(invalid)), list(dict.fromkeys(experimental))


def _metric_is_expected(metric, row, source_policy):
    if source_policy and source_policy.get("status") == "unavailable":
        return False
    requested = row.get("requested_config") or row.get("config") or {}
    if metric["state_field"] == "ai":
        return bool(requested.get("load") or requested.get("show_depth"))
    return True


def qualify_metrics(row):
    """Qualify every span independently so one experimental clock domain does not taint others."""
    invalid, experimental = _environment_reasons(row)
    effective = row.get("effective_config") or {}
    effective_source = effective.get("effective_source")
    effective_transport = effective.get("transport")
    spans = row.get("spans") or {}
    diagnostics = row.get("metric_diagnostics") or {}
    target = int(row.get("samples_target") or 0)
    output = {}
    requested = canonicalize_run_request(row.get("requested_config") or row.get("config") or {})
    application_id = effective.get("application_id") or requested.get("application_id")
    if not application_id:
        distributed = (effective.get("topology") == "distributed"
                       or bool(requested.get("distributed")))
        try:
            application_id = descriptor_catalog.application_id_for_topology(distributed)
        except ValueError:
            application_id = None
    try:
        application = (descriptor_catalog.application_descriptor(application_id)
                       if application_id else None)
    except ValueError:
        application = None
    application_metrics = set((application or {}).get("metric_ids") or ())
    application_topology = (application or {}).get("topology")

    for metric in SPAN_METRICS:
        metric_id = metric["id"]
        field = metric["state_field"]
        stats = spans.get(field) or {}
        count = int(stats.get("n") or 0)
        source_policy = validity = None
        default_policy = metric.get("default_qualification")
        transport_policy = (metric.get("transport_qualification") or {}).get(
            effective_transport)
        topology_policy = (metric.get("topology_qualification") or {}).get(
            application_topology)
        if metric.get("source_qualification") and effective_source:
            try:
                _source_id, source_policy, validity = descriptor_catalog.metric_source_policy(
                    metric_id, effective_source)
            except ValueError:
                source_policy = None
        expected = _metric_is_expected(metric, row, source_policy)
        unsupported_by_application = bool(application and metric_id not in application_metrics)
        if unsupported_by_application:
            expected = False
        if transport_policy and transport_policy.get("status") == "unavailable":
            expected = False
        if topology_policy and topology_policy.get("status") == "unavailable":
            expected = False
        reasons = list(invalid if invalid else experimental)
        status = "invalid" if invalid else ("experimental" if experimental
                                             else "comparison-grade")
        interpretation = (source_policy or {}).get("interpretation", "same-clock-elapsed-time")

        if not expected:
            if count:
                status = "invalid"
                reasons = [
                    (f"application {application_id!r} does not emit this metric, but samples "
                     "were produced") if unsupported_by_application else
                    "metric produced samples although its policy marks it unavailable"
                ]
            else:
                status = "unavailable"
                reasons = [(f"application {application_id!r} does not emit this metric"
                            if unsupported_by_application else None)
                           or (topology_policy or {}).get("reason")
                           or (source_policy or {}).get("reason")
                           or "metric was not requested in this configuration"]
        elif count <= 0:
            status = "invalid"
            reasons.append("expected metric has no samples")
        else:
            if target and count < target:
                status = "invalid"
                reasons.append(f"metric has {count}/{target} required fixed samples")
            elif count < MIN_P99_SAMPLES and status != "invalid":
                status = "experimental"
                reasons.append(
                    f"p99 from {count} samples is exploratory; at least {MIN_P99_SAMPLES} are required")
            if default_policy and default_policy.get("status") == "experimental":
                if status != "invalid":
                    status = "experimental"
                interpretation = default_policy["interpretation"]
                reasons.append(default_policy["reason"])
            if source_policy and source_policy.get("status") == "experimental":
                if status != "invalid":
                    status = "experimental"
                reasons.append(source_policy["reason"])
            if transport_policy and transport_policy.get("status") == "experimental":
                if status != "invalid":
                    status = "experimental"
                interpretation = transport_policy["interpretation"]
                reasons.append(transport_policy["reason"])
            if topology_policy and topology_policy.get("status") == "experimental":
                if status != "invalid":
                    status = "experimental"
                interpretation = topology_policy["interpretation"]
                reasons.append(topology_policy["reason"])
            if metric_id == "photon_to_memory" and effective_source == "hsb":
                offset = effective.get("ptp_offset_ns")
                if (effective.get("ptp_locked") is not True or type(offset) is not int
                        or not (abs(offset) < 10_000)):
                    reasons.append(
                        "HSB PTP lock/offset evidence is incomplete; PTP evidence cannot by itself "
                        "promote this cross-clock observation")

            metric_diagnostics = diagnostics.get(metric_id) or {}
            invalid_codes = set((validity or {}).get("invalid_diagnostics") or ())
            observed_invalid = [code for code in invalid_codes
                                if int(metric_diagnostics.get(code) or 0) > 0]
            if observed_invalid:
                status = "invalid"
                reasons.extend(
                    f"{DIAGNOSTIC_REASONS.get(code, code)} "
                    f"({int(metric_diagnostics[code])} record(s))"
                    for code in observed_invalid)
        entry = {
            "status": status,
            "reasons": list(dict.fromkeys(reason for reason in reasons if reason)),
            "sample_count": count,
            "sample_target": target if expected else 0,
            "interpretation": interpretation,
        }
        if diagnostics.get(metric_id):
            entry["diagnostics"] = dict(diagnostics[metric_id])
        output[metric_id] = entry
    return output


def qualify_result(row):
    """Derive overall status from independently qualified metrics and row-wide provenance."""
    invalid, experimental = _environment_reasons(row)
    metric_qualifications = qualify_metrics(row)
    for metric_id, qualification in metric_qualifications.items():
        if METRIC_BY_ID[metric_id].get("diagnostic_only"):
            continue
        if qualification["status"] not in ("invalid", "experimental"):
            continue
        label = METRIC_BY_ID[metric_id]["label"]
        reasons = qualification.get("reasons") or [qualification["status"]]
        target = invalid if qualification["status"] == "invalid" else experimental
        target.extend(f"{label}: {reason}" for reason in reasons
                      if reason not in invalid and reason not in experimental)
    if invalid:
        return "invalid", list(dict.fromkeys(invalid + experimental))
    if experimental:
        return "experimental", list(dict.fromkeys(experimental))
    return "comparison-grade", []


class Capture:
    """A closed set of n samples from one run, taken after that run has settled.

    Owned by the driver, fed by the aggregator's reader thread. The two never touch it at the same
    time by construction: the reader stops feeding the moment `done` is set, and the driver only
    reads the sample lists after seeing `done`.
    """

    def __init__(self, run_id, samples, budget_ms=FRAME_BUDGET_MS, require_ai=False,
                 effective_source=None):
        self.run_id = run_id
        self.target = samples
        self.require_ai = bool(require_ai)
        self.effective_source = effective_source
        self.budget_ms = budget_ms
        self.data = {k: [] for k in SPANS}
        self.gaps = 0            # frames the pipeline never delivered during the capture window
        self.misses = 0          # frames whose host-side path exceeded the frame budget
        self.host_frames = 0     # frames for which the host-side path was measurable
        self.started_at = None   # wall time of the first accepted sample
        self.last_at = None      # time of the most recent accepted sample (live or record clock)
        self.done = False
        self.aborted = None      # reason string, or None
        self.outcome = "complete"  # complete, failed, or explicitly aborted by the user
        self.metric_diagnostics = {}
        # The independent AI stream stores a cumulative admission-drop counter in aux.  Keep the
        # counter endpoints alongside the accepted latency samples: a fixed-N accepted set without
        # its skipped-input denominator can make an overloaded branch look perfectly complete.
        self.ai_baseline_drops = None
        self.ai_last_drops = None
        self.ai_admission_window = None
        self.ai_evidence_prefix_records = 0
        self.sample_window = "live-first-accepted"

    def feed(self, frame_idx, last_frame, compute, prep, transport, ai, now, readout=None,
             frame_prep_gpu=None,
             metric_diagnostics=()):
        if self.done:
            return
        if self.started_at is None:
            self.started_at = now
        if len(self.data["compute"]) >= self.target:
            # Distributed AI can finish after the critical target. Do not grow the other fixed-N
            # spans while waiting for its role file to reach the same target.
            self.maybe_done()
            return
        # A jump in the sensor's frame index is a frame the pipeline never processed. Counted
        # inside the capture window only, so it describes THIS configuration rather than including
        # the drops every pipeline takes while starting up.
        if last_frame is not None and frame_idx > last_frame + 1:
            self.gaps += int(frame_idx - last_frame - 1)
        d = self.data
        d["compute"].append(compute)
        d["host_path"].append(compute + (prep or 0.0))
        self.last_at = now
        if prep is not None:
            d["prep"].append(prep)
        if frame_prep_gpu is not None:
            d["frame_prep_gpu"].append(frame_prep_gpu)
        # The deadline that matters is the whole host-side path: from frame arrival to result. When
        # tf is absent, compute already represents the complete t1->t2 span, so it remains eligible
        # rather than silently producing no deadline statistic.
        self.host_frames += 1
        if d["host_path"][-1] > self.budget_ms:
            self.misses += 1
        if transport is not None:
            d["transport"].append(transport)
        if readout is not None and self.effective_source == "hsb":
            d["readout"].append(readout)
        if ai is not None:
            # Compatibility path for an old inline AI duration.  It can fill the latency series,
            # but it deliberately does not invent admission evidence; qualification will reject a
            # requested AI result whose independent cumulative counter is absent.
            d["ai"].append(ai)
        for code in metric_diagnostics:
            metric_ids = (("sensor_readout", "photon_to_memory")
                          if code == "negative_sensor_readout"
                          else ("photon_to_memory",))
            for metric_id in metric_ids:
                values = self.metric_diagnostics.setdefault(metric_id, {})
                values[code] = int(values.get(code) or 0) + 1
        self.maybe_done()

    def add_ai(self, value, cumulative_drops=None, baseline_drops=None,
               admission_window=None):
        """Add one accepted AI latency and its native cumulative drop-counter snapshot."""
        if self.done or value is None or len(self.data["ai"]) >= self.target:
            self.maybe_done()
            return
        if (type(cumulative_drops) is not int or cumulative_drops < 0
                or (baseline_drops is not None
                    and (type(baseline_drops) is not int or baseline_drops < 0))):
            self.finish("AI admission-drop evidence is missing or malformed")
            return
        if self.ai_baseline_drops is None:
            baseline = cumulative_drops if baseline_drops is None else baseline_drops
            if baseline > cumulative_drops:
                self.finish("AI cumulative admission drops precede an invalid baseline")
                return
            self.ai_baseline_drops = baseline
            self.ai_admission_window = admission_window or "first-accepted-sample"
        if self.ai_last_drops is not None and cumulative_drops < self.ai_last_drops:
            self.finish("AI cumulative admission drops regressed inside the capture window")
            return
        self.ai_last_drops = cumulative_drops
        self.data["ai"].append(value)
        self.maybe_done()

    def maybe_done(self):
        self.done = (len(self.data["compute"]) >= self.target
                     and (not self.require_ai or len(self.data["ai"]) >= self.target))

    def finish(self, reason=None, outcome="failed"):
        self.done = True
        if reason:
            self.aborted = reason
            self.outcome = "aborted" if outcome == "aborted" else "failed"

    def result(self):
        ai_n = len(self.data["ai"])
        have_ai_drop_evidence = (self.ai_baseline_drops is not None
                                 and self.ai_last_drops is not None)
        ai_drops = (max(0, self.ai_last_drops - self.ai_baseline_drops)
                    if have_ai_drop_evidence else None)
        ai_attempts = (ai_n + ai_drops if ai_drops is not None else None)
        return {
            "spans": {k: summarize(v, SPAN_AGGREGATIONS.get(k, ()))
                      for k, v in self.data.items()},
            "gaps": self.gaps,
            "budget_ms": round(self.budget_ms, 2),
            "deadline_miss_pct": (round(100.0 * self.misses / self.host_frames, 2)
                                  if self.host_frames else None),
            # Measure the accepted fixed-N window itself. Using wall time at serialization made
            # quiet/offline capture report almost zero because all records were decoded together
            # after the run; using the first/last accepted sample works for both acquisition paths.
            "seconds": (round(max(0.0, self.last_at - self.started_at), 1)
                        if self.started_at is not None and self.last_at is not None else 0.0),
            "samples_target": self.target,
            "ai_samples_required": self.target if self.require_ai else 0,
            "ai_coverage_pct": (round(100.0 * min(ai_n, self.target) / self.target, 2)
                                if self.require_ai and self.target else None),
            "ai_admission_drops": ai_drops if self.require_ai else None,
            "ai_input_attempts": ai_attempts if self.require_ai else None,
            "ai_admission_drop_pct": (
                round(100.0 * ai_drops / ai_attempts, 2)
                if self.require_ai and ai_attempts else None),
            "ai_acceptance_pct": (
                round(100.0 * ai_n / ai_attempts, 2)
                if self.require_ai and ai_attempts else None),
            "ai_admission_window": (self.ai_admission_window if self.require_ai else None),
            "ai_cumulative_drops_start": (
                self.ai_baseline_drops if self.require_ai else None),
            "ai_cumulative_drops_end": self.ai_last_drops if self.require_ai else None,
            "ai_evidence_prefix_records": (
                self.ai_evidence_prefix_records if self.require_ai else 0),
            "sample_window": self.sample_window,
            "short": (len(self.data["compute"]) < self.target
                      or (self.require_ai and ai_n < self.target)),
            "aborted": self.aborted,
            "outcome": self.outcome,
            "metric_diagnostics": {
                metric_id: dict(values)
                for metric_id, values in self.metric_diagnostics.items()
            },
        }


class Bench:
    """Experiment registry + benchmark driver, one instance for the whole aggregator.

    `launch(host_id, action, config)` and `host_state(host_id)` are injected so this module never
    imports the aggregator -- the aggregator owns ssh and the live state, this owns the schedule.
    `host_state` must return a dict with at least run_id, status and clocks.

    `host_name(host_id)` is injected for the same reason and used only for the export. The UI puts
    the device's name in front of every label at render time so a rename is picked up everywhere;
    a CSV has no render time, so the name is resolved into a column as the file is written.
    """

    def __init__(self, launch, host_state, store_dir, host_name=None,
                 quiet=None, read_records=None, host_identity=None, sensitive_values=None,
                 operation_lease=None, current_readiness=None,
                 graphics_attestation_required=False, collect_runtime_log=None):
        self._launch = launch
        self._host_state = host_state
        # (begin, end) for suspending this host's live stream, and a reader for the finished run
        # file. None on both -> the driver behaves as it did before, streaming throughout, which
        # is what the unit tests use unless they are specifically exercising quiet capture.
        self._quiet = quiet
        self._read_records = read_records
        self._host_name = host_name or (lambda hid: f"host {hid}")
        self._host_identity = host_identity or (
            lambda hid: {"device_uuid": f"host-id:{hid}", "name": self._host_name(hid)})
        self._sensitive_values = sensitive_values or (lambda: ())
        self._current_readiness = current_readiness or (lambda _hid: {})
        self._collect_runtime_log = collect_runtime_log
        self._graphics_attestation_required = bool(graphics_attestation_required)
        self._operation_lease = operation_lease
        self._active_operation_lease = None
        self.dir = Path(store_dir)
        self._lock = threading.Lock()
        self._captures = {}        # host_id -> Capture, armed. Read lock-free by the reader.
        self.queue = {}            # host_id -> [experiment]
        self.results = []          # every completed point, newest last
        self._next_id = 1
        self.run = None            # live driver state, or None
        self._stop = threading.Event()
        self._load()

    # -- persistence ---------------------------------------------------------------------------
    # Results live on disk from the moment they exist. A measurement that only exists in a browser
    # tab is one refresh away from having to be re-run, and re-running is minutes of bench time.

    def _load(self):
        label_v = 1
        loaded_unified = False
        state_path = self.dir / "state.json"
        backup_path = self.dir / "state.json.bak"
        state_present = state_path.exists() or backup_path.exists()
        legacy_present = ((self.dir / "queue.json").exists()
                          or (self.dir / "results.json").exists())
        for candidate in (state_path, backup_path):
            try:
                saved = json.loads(candidate.read_text(encoding="utf-8"))
                if int(saved.get("schema_version", 0)) != STORE_SCHEMA_VERSION:
                    raise ValueError("unsupported benchmark state schema")
                if not isinstance(saved.get("queue", {}), dict) or not isinstance(
                        saved.get("results", []), list):
                    raise ValueError("benchmark state queue/results have invalid types")
                candidate_queue = {int(k): v for k, v in saved.get("queue", {}).items()}
                candidate_results = list(saved.get("results") or [])
                if (any(not isinstance(experiments, list)
                        or any(not isinstance(experiment, dict) for experiment in experiments)
                        for experiments in candidate_queue.values())
                        or any(not isinstance(row, dict) for row in candidate_results)):
                    raise ValueError("benchmark state contains malformed experiment/result rows")
                self.queue = candidate_queue
                self.results = candidate_results
                self._next_id = int(saved.get("next_id", 1))
                label_v = int(saved.get("label_v", 1))
                loaded_unified = True
                if candidate == backup_path:
                    # Restore a known-good commit boundary before any migration save can rotate a
                    # corrupt current file over the recovery generation.
                    _atomic_write(state_path, candidate.read_bytes())
                break
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        if state_present and not loaded_unified:
            raise RuntimeError(
                f"benchmark state and backup are unreadable in {self.dir}; refusing to replace "
                "them with an empty generation"
            )
        try:
            if loaded_unified:
                raise FileNotFoundError
            q = json.loads((self.dir / "queue.json").read_text(encoding="utf-8"))
            self.queue = {int(k): v for k, v in q.get("queue", {}).items()}
            self._next_id = int(q.get("next_id", 1))
            label_v = int(q.get("label_v", 1))
        except (OSError, ValueError, TypeError):
            pass
        try:
            if loaded_unified:
                raise FileNotFoundError
            value = json.loads((self.dir / "results.json").read_text(encoding="utf-8"))
            self.results = value if isinstance(value, list) else []
        except (OSError, ValueError, TypeError):
            if not loaded_unified:
                self.results = []
        identity_changed = self._migrate_identities()
        request_changed = self._migrate_run_requests()
        runtime_changed = self._migrate_pending_runtime_logs()
        # Importing the dashboard must not create an empty, registry-hash-namespaced results
        # directory. Persist on the first mutation, or when an existing legacy generation really
        # needs migration. This also keeps repeated test/import probes from polluting results/.
        persisted_generation = state_present or legacy_present
        if persisted_generation and label_v < LABEL_VERSION:
            self._strip_baked_host_names()
            self._save()
        elif (identity_changed or request_changed or runtime_changed
              or (legacy_present and not loaded_unified)):
            self._save()

    def _migrate_pending_runtime_logs(self):
        """Close a diagnostic half-state left by controller interruption without target I/O."""
        changed = False
        for row in self.results:
            evidence = row.get("runtime_log")
            if isinstance(evidence, dict) and evidence.get("status") == "pending":
                row["runtime_log"] = {
                    "status": "unavailable",
                    "reason": "controller stopped before post-run log collection",
                }
                changed = True
        return changed

    def _identity(self, host_id):
        try:
            value = dict(self._host_identity(host_id) or {})
        except Exception:
            value = {}
        value.setdefault("device_uuid", f"host-id:{host_id}")
        value.setdefault("name", self._host_name(host_id))
        return value

    def _migrate_identities(self):
        """Make legacy identity explicit without attributing history to today's hardware."""
        changed = False
        for host_id, experiments in self.queue.items():
            current = self._identity(host_id)
            for exp in experiments:
                if not exp.get("device_uuid"):
                    # A queued request has not measured anything yet; binding it to the device now
                    # prevents a later recycled slot from inheriting it.
                    exp["device_uuid"] = current["device_uuid"]
                    exp["host_name"] = current["name"]
                    changed = True
        for row in self.results:
            if not row.get("device_uuid"):
                # There is no defensible way to infer physical identity from an old recyclable
                # host_id. Preserve the row under a stable legacy identity and label it visibly.
                hid = row.get("host_id")
                row["device_uuid"] = f"legacy-unverified-host-{hid}"
                row.setdefault("host_name", self._host_name(hid))
                row["legacy_unverified"] = True
                changed = True
            metric_qualifications = qualify_metrics(row)
            qualification, reasons = qualify_result(row)
            if (row.get("qualification") != qualification
                    or row.get("qualification_reasons") != reasons
                    or row.get("metric_qualifications") != metric_qualifications
                    or row.get("qualification_policy_version") != QUALIFICATION_POLICY_VERSION):
                row["metric_qualifications"] = metric_qualifications
                row["qualification"] = qualification
                row["qualification_reasons"] = reasons
                row["qualification_policy_version"] = QUALIFICATION_POLICY_VERSION
                changed = True
        return changed

    def _migrate_run_requests(self):
        """Make alias-only queued requests replayable without changing their meaning."""
        changed = False
        for experiments in self.queue.values():
            for experiment in experiments:
                config = experiment.get("config")
                if isinstance(config, dict):
                    normalized = canonicalize_run_request(config)
                    if normalized != config:
                        experiment["config"] = normalized
                        changed = True
        return changed

    @staticmethod
    def _with_qualification(row):
        value = dict(row)
        # ``aborted`` predates the explicit lifecycle outcome and stores the reason for every
        # incomplete row, including genuine runtime failures.  Normalize legacy exports without
        # rewriting historical measurement evidence in place: only an explicit user stop is an
        # Aborted outcome; other incomplete rows are Failed.
        value["outcome"] = _result_outcome(value)
        value["metric_qualifications"] = qualify_metrics(value)
        value["qualification"], value["qualification_reasons"] = qualify_result(value)
        value["qualification_policy_version"] = QUALIFICATION_POLICY_VERSION
        return value

    def _strip_baked_host_names(self):
        """One-time: drop the device name that used to be baked into stored labels.

        The UI now prepends the device's name when it draws the table, so a name in the stored
        label would print twice. Stripping is done HERE, once, rather than guessed at render time,
        because after a rename the old name is simply gone -- there is no string left to match
        against, and a table reading "Bench T7000 · T7000 · baseline" is the best a heuristic can
        do. Migrating the data has no such ambiguity: right now the stored prefix still equals the
        registry name, so this is the last moment the two can be matched with certainty.
        """
        n = 0
        for host_id, exps in self.queue.items():
            for exp in exps:
                n += self._strip_one(host_id, exp)
        for row in self.results:
            n += self._strip_one(row.get("host_id"), row)
        if n:
            print(f"[bench] removed the device name from {n} stored label(s); the UI adds it now",
                  flush=True)

    def _strip_one(self, host_id, obj):
        prefix = f"{self._host_name(host_id)} · "
        if isinstance(obj.get("label"), str) and obj["label"].startswith(prefix):
            obj["label"] = obj["label"][len(prefix):] or obj["label"]
            return 1
        return 0

    def _save(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        q = {"queue": {str(k): v for k, v in self.queue.items()},
             "next_id": self._next_id, "label_v": LABEL_VERSION}
        unified = dict(q, schema_version=STORE_SCHEMA_VERSION, results=self.results)
        # state.json is the transaction boundary. Preserve the prior complete generation first;
        # failure of either operation propagates so callers never report an in-memory-only change.
        state_path = self.dir / "state.json"
        if state_path.is_file():
            _atomic_write(self.dir / "state.json.bak", state_path.read_bytes())
        _atomic_write(state_path, json.dumps(unified, indent=1) + "\n")
        # Compatibility mirrors are not commit boundaries. Warn if one fails after state.json has
        # committed; turning that into an API failure would falsely imply the durable mutation did
        # not happen.
        for path, payload in (
            (self.dir / "queue.json", json.dumps(q, indent=1) + "\n"),
            (self.dir / "results.json", json.dumps(self.results, indent=1) + "\n"),
        ):
            try:
                _atomic_write(path, payload)
            except OSError as exc:
                print(f"[bench] compatibility mirror {path.name} failed: {exc}", flush=True)

    # -- registry ------------------------------------------------------------------------------

    def _next_seq(self, host_id):
        """The next auto-label number for this device.

        Derived from the highest seq currently in that host's queue rather than kept in a counter,
        so it survives a restart without another persisted field, and so deleting the last point
        frees its number instead of leaving a gap. Numbers are per DEVICE -- "T7000-1" and
        "Mini-1" are both first points, which is what someone reading the table expects.
        """
        current_uuid = self._identity(host_id)["device_uuid"]
        used = [e.get("seq") or 0 for e in self.queue.get(host_id, [])
                if e.get("device_uuid") == current_uuid]
        return max(used, default=0) + 1

    def display_label(self, host_id, exp):
        """What this point is CALLED, resolved now rather than stored.

        One place, because three consumers need the same answer and they must not drift: the live
        progress line (`run.point`, which the UI matches rows against), the CSV export (which has
        no render step, so the name has to become a column value), and the UI itself.
        """
        lbl = (exp or {}).get("label") or ""
        if lbl:
            return lbl
        return f"{self._host_name(host_id)}-{(exp or {}).get('seq') or 1}"

    def register(self, host_id, config, label="", repeats=1, samples=DEFAULT_SAMPLES,
                 graphics_expected=None):
        if not isinstance(config, dict):
            raise ValueError("experiment config must be a JSON object")
        label = validate_benchmark_label(label)
        identity = self._identity(host_id)
        if graphics_expected is None:
            graphics_expected = bool(config.get("graphical_desktop", True))
        if graphics_expected is not None and type(graphics_expected) is not bool:
            raise ValueError("graphics_expected must be a boolean")
        if self._graphics_attestation_required and type(graphics_expected) is not bool:
            raise ValueError(
                "current GDM state is unknown; wait for the host probe and register again"
            )
        try:
            repeat_count = max(1, min(20, int(repeats or 1)))
            sample_count = max(100, min(50000, int(samples or DEFAULT_SAMPLES)))
        except (TypeError, ValueError) as exc:
            raise ValueError("repeats and samples must be integers") from exc
        with self._lock:
            before_queue, before_next = copy.deepcopy(self.queue), self._next_id
            exp = {
            "id": self._next_id,
            # AUTO-LABELLED POINTS STORE NO NAME, ONLY A NUMBER.
            #
            # The default label is "<device>-<n>", but the device part is NOT baked in here. It is
            # resolved wherever the label is displayed, from the registry, for the same reason
            # expLabel() has always done it: a name stored on the day you registered goes stale the
            # moment someone renames the machine in Settings, and after a rename there is no string
            # left to match against -- which is exactly the mess LABEL_VERSION = 2 had to migrate
            # out of once already. A sequence number cannot go stale.
            #
            # It also stops being a duplicate of the Configuration column. The label used to be
            # generated FROM the config ("nbody 32k · DA3-BASE @504 · no knobs"), so the table
            # printed the same sentence twice and neither column was a short handle you could
            # refer to out loud.
            "label": label,
            "seq": self._next_seq(host_id),
            "repeats": repeat_count,
            "samples": sample_count,
            "config": dict(config),
            # A benchmark compares against the desktop state intended at registration. This is
            # deliberately metadata, not an application run-request field.
            "graphics_expected": graphics_expected,
            "device_uuid": identity["device_uuid"],
            "host_name": identity["name"],
            # WHEN it was registered. The queue survives an aggregator restart, so a point can sit
            # in it for days -- and "did I register this before or after I changed the cabling"
            # is not answerable from a label. Stamped here rather than derived from the id,
            # because ids are monotonic but say nothing about wall-clock time.
            "registered_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._next_id += 1
            self.queue.setdefault(host_id, []).append(exp)
            try:
                self._save()
            except OSError:
                self.queue, self._next_id = before_queue, before_next
                raise
        return exp

    def _belongs_to_current(self, host_id, obj):
        # Missing can occur only in an in-memory legacy/test injection; persisted data is migrated
        # before any public operation. Treat it as current long enough for the operation to stamp
        # or remove it rather than making the row impossible to manage.
        return not obj.get("device_uuid") or \
            obj.get("device_uuid") == self._identity(host_id)["device_uuid"]

    def update(self, host_id, exp_id, label=None, repeats=None, samples=None):
        """Change one's mind about a registered point, without re-registering it.

        Only the three things that do not affect WHAT is measured: its name, how many times, and
        how many samples. The CONFIG is deliberately not editable -- it was captured from the
        controls at registration, and letting it be edited here would break the one guarantee the
        queue makes, that a row describes the configuration the dashboard actually staged.

        Refuses while a run is active: the driver expanded the queue into points when it started,
        so an edit now would show in the table without changing what is being measured.

        Refuses once the point HAS RESULTS, which is the more important rule. A measured row is a
        record -- it carries a timestamp, a clock-lock state and a configuration, and it has very
        likely been exported. Renaming the queue entry afterwards leaves the two tables disagreeing
        about what the same experiment is called, and changing its sample count leaves repeats of
        "one experiment" that are not comparable with each other. If you want different settings,
        register another point; that is what the queue is for.
        """
        with self._lock:
            before_queue = copy.deepcopy(self.queue)
            if self.run and self.run.get("active"):
                return False, "a benchmark is running"
            if any(r.get("experiment_id") == exp_id and r.get("host_id") == host_id
                   and (not r.get("device_uuid") or self._belongs_to_current(host_id, r))
                   for r in self.results):
                return False, "this experiment has already been measured"
            for e in self.queue.get(host_id, []):
                if not self._belongs_to_current(host_id, e):
                    continue
                if e["id"] != exp_id:
                    continue
                identity = self._identity(host_id)
                e.setdefault("device_uuid", identity["device_uuid"])
                e.setdefault("host_name", identity["name"])
                if label is not None:
                    e["label"] = validate_benchmark_label(label)
                    # Clearing the box hands the point back to the auto default, so it needs a
                    # number. Points registered before `seq` existed have none, and every one of
                    # them would otherwise resolve to "<device>-1" -- several rows sharing a name
                    # is worse than the config-derived label they came from. Assigned lazily, and
                    # only when there is genuinely no number to keep.
                    if not e["label"] and not e.get("seq"):
                        e["seq"] = self._next_seq(host_id)
                if repeats is not None:
                    e["repeats"] = max(1, min(20, int(repeats)))
                if samples is not None:
                    e["samples"] = max(100, min(50000, int(samples))) if int(samples) else \
                        DEFAULT_SAMPLES
                try:
                    self._save()
                except OSError:
                    self.queue = before_queue
                    raise
                return True, ""
            return False, f"no experiment {exp_id} on host {host_id}"

    def unregister(self, host_id, exp_id):
        with self._lock:
            before = copy.deepcopy(self.queue)
            self.queue[host_id] = [e for e in self.queue.get(host_id, [])
                                   if e["id"] != exp_id or not self._belongs_to_current(host_id, e)]
            try:
                self._save()
            except OSError:
                self.queue = before
                raise

    def clear_queue(self, host_id):
        with self._lock:
            before = copy.deepcopy(self.queue)
            self.queue[host_id] = [e for e in self.queue.get(host_id, [])
                                   if not self._belongs_to_current(host_id, e)]
            try:
                self._save()
            except OSError:
                self.queue = before
                raise

    def clear_queue_all(self):
        """Atomically remove every registered experiment in the visible lab queue."""
        with self._lock:
            before = copy.deepcopy(self.queue)
            self.queue = {}
            try:
                self._save()
            except OSError:
                self.queue = before
                raise

    def clear_results(self, host_id=None):
        with self._lock:
            before = copy.deepcopy(self.results)
            self.results = [r for r in self.results
                            if host_id is not None and
                            (r["host_id"] != host_id or not self._belongs_to_current(host_id, r))]
            try:
                self._save()
            except OSError:
                self.results = before
                raise
            retained = {rel for row in self.results for rel in (row.get("raw_files") or [])}
            removed = {rel for row in before for rel in (row.get("raw_files") or [])}
            self._purge_raw_files(removed - retained)
            retained_diagnostics = {
                rel for row in self.results
                for rel in self._runtime_diagnostic_paths(row)
            }
            removed_diagnostics = {
                rel for row in before
                for rel in self._runtime_diagnostic_paths(row)
            }
            self._purge_diagnostic_files(removed_diagnostics - retained_diagnostics)

    def _purge_raw_files(self, relative_paths):
        raw_root = (self.dir / "raw").resolve()
        for rel in relative_paths:
            path = Path(str(rel))
            if path.is_absolute() or not path.parts or path.parts[0] != "raw" or ".." in path.parts:
                print(f"[bench] refusing unsafe raw artifact path during cleanup: {rel!r}",
                      flush=True)
                continue
            target = (self.dir / path).resolve()
            try:
                target.relative_to(raw_root)
                target.unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                print(f"[bench] could not remove unreferenced raw artifact {rel}: {exc}",
                      flush=True)

    @staticmethod
    def _runtime_diagnostic_paths(row):
        evidence = row.get("runtime_log") or {}
        if not isinstance(evidence, dict):
            return []
        return [evidence[key] for key in ("log_file", "command_file")
                if isinstance(evidence.get(key), str)]

    def _purge_diagnostic_files(self, relative_paths):
        root = (self.dir / "logs").resolve()
        for rel in relative_paths:
            path = Path(str(rel))
            if (path.is_absolute() or len(path.parts) != 2 or path.parts[0] != "logs"
                    or ".." in path.parts):
                print(f"[bench] refusing unsafe runtime diagnostic path: {rel!r}", flush=True)
                continue
            target = (self.dir / path).resolve()
            try:
                target.relative_to(root)
                target.unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                print(f"[bench] could not remove runtime diagnostic {rel}: {exc}", flush=True)

    # -- physical-source validation -----------------------------------------------------------

    @staticmethod
    def _physical_config(config):
        """Remove only the topology selector from one otherwise exact run request."""
        normalized = canonicalize_run_request(config or {})
        for key in ("application_id", "distributed"):
            normalized.pop(key, None)
        return normalized

    @staticmethod
    def _effective_physical_contract(effective):
        """Return all settings except identities expected to differ by run or topology.

        A deny-list makes a newly added effective setting a comparison axis by default.  That is
        safer than silently ignoring it until this validator happens to learn its name.
        """
        excluded = {
            "application_id", "topology", "distributed", "binary_sha256",
            "run_id", "run_uuid", "start_unix_s", "start_unix_ns",
            # Runtime thread rows and the PID-keyed affinity map are per-run observations. Their
            # policies are already reduced into scheduling_effective and independently required
            # by effective_mismatches; comparing raw PIDs/TIDs would make even two identical
            # repeats unequal. Preserve the complete observations in evidence, just do not treat
            # process identity as a user-selectable setting.
            "runtime_threads", "os_scheduling_evidence",
            # PTP is validated and retained for every row.  Offset and cold/warm convergence are
            # observations, not settings, so they are not required to be byte-identical.
            "ptp_offset_ns", "ptp_warm_start",
        }
        return {key: copy.deepcopy(value) for key, value in effective.items()
                if key not in excluded}

    def _raw_validation_evidence(self, row):
        """Re-decode raw role files and require exact agreement with their stored summary."""
        raw_files = row.get("raw_files") or []
        if not isinstance(raw_files, list) or not raw_files:
            raise ValueError("physical validation requires retained raw wire evidence")
        roles = {}
        raw_digests = {}
        unresolved_raw_root = self.dir / "raw"
        if unresolved_raw_root.is_symlink():
            raise ValueError("raw evidence directory must not be a symbolic link")
        raw_root = unresolved_raw_root.resolve()
        pattern = re.compile(
            rf"raw/[0-9a-f]{{24}}-(critical|ai)-wire-v{metrics_wire.VERSION}\.bin"
        )
        for rel in raw_files:
            if not isinstance(rel, str) or not pattern.fullmatch(rel):
                raise ValueError(f"row has unsafe or unsupported raw evidence path {rel!r}")
            unresolved = self.dir / Path(rel)
            if unresolved.is_symlink():
                raise ValueError(f"raw evidence {rel!r} must not be a symbolic link")
            path = unresolved.resolve()
            try:
                path.relative_to(raw_root)
            except ValueError as exc:
                raise ValueError("raw evidence escapes the benchmark store") from exc
            if not path.is_file():
                raise ValueError(f"raw evidence {rel!r} is missing or is not a regular file")
            size = path.stat().st_size
            if size <= 0 or size > MAX_BUNDLE_RAW_FILE_BYTES:
                raise ValueError(f"raw evidence {rel!r} has an invalid size")
            payload = path.read_bytes()
            if len(payload) != size or len(payload) > MAX_BUNDLE_RAW_FILE_BYTES:
                raise ValueError(f"raw evidence {rel!r} changed while it was read")
            if not payload or len(payload) % metrics_wire.RECORD_SIZE:
                raise ValueError(f"raw evidence {rel!r} is empty or torn")
            role = pattern.fullmatch(rel).group(1)
            if role in roles:
                raise ValueError(f"row has duplicate {role} raw evidence")
            records = [
                metrics_wire.RECORD.unpack_from(payload, offset)
                for offset in range(0, len(payload), metrics_wire.RECORD_SIZE)
            ]
            roles[role] = records
            raw_digests[role] = hashlib.sha256(payload).hexdigest()

        target = row.get("samples_target")
        if type(target) is not int or target < PHYSICAL_SOURCE_MIN_SAMPLES:
            raise ValueError(
                f"physical validation requires at least {PHYSICAL_SOURCE_MIN_SAMPLES} samples")
        if "critical" not in roles or len(roles["critical"]) != target:
            raise ValueError(
                f"raw critical evidence must contain exactly {target} fixed-N records")
        requested = canonicalize_run_request(row.get("requested_config") or row.get("config") or {})
        require_ai = bool(requested.get("load") or requested.get("show_depth"))
        if require_ai or "ai" in roles:
            raise ValueError("physical source readiness uses the baseline path with AI disabled")

        effective = row.get("effective_config") or {}
        budget_ms = row.get("budget_ms")
        if (isinstance(budget_ms, bool) or not isinstance(budget_ms, (int, float))
                or not math.isfinite(float(budget_ms)) or float(budget_ms) <= 0):
            raise ValueError("physical result has no valid positive frame budget")
        cap = Capture(
            row.get("run_id"), target,
            budget_ms=float(budget_ms),
            require_ai=False,
            effective_source=effective.get("effective_source"),
        )
        cap.fps = row.get("fps")
        self._fill_from_records(cap, {
            "critical": roles["critical"],
            "ai": [],
            "capture_window": "post-baseline-fixed-n",
            "ai_prefix_records": 0,
        }, target, finish_short=True)
        recomputed = cap.result()
        mismatches = [key for key in PHYSICAL_CAPTURE_FIELDS
                      if row.get(key) != recomputed.get(key)]
        if mismatches:
            raise ValueError(
                "raw evidence does not reproduce stored result field(s): "
                + ", ".join(mismatches)
            )
        return raw_digests, recomputed

    def validate_physical_source(self, host_id, experiment_ids, readiness, source=None):
        """Validate an explicit two-topology physical baseline and return immutable evidence.

        This is an evidence operation only.  It does not mutate readiness; the authenticated
        server route writes the evidence artifact first and then installs its bounded reference.
        """
        if (not isinstance(experiment_ids, list) or len(experiment_ids) != 2
                or any(type(value) is not int or value <= 0 for value in experiment_ids)
                or len(set(experiment_ids)) != 2):
            raise ValueError("experiment_ids must contain two distinct positive integers")
        if not isinstance(readiness, dict):
            raise ValueError("current device readiness is unavailable")
        if readiness.get("status") != "ready":
            raise ValueError("physical validation requires operational readiness status ready")
        if not synthetic_smoke_ready(readiness):
            raise ValueError("physical validation requires current load smoke in both topologies")
        source = readiness.get("selected_source") if source is None else source
        if source not in {"hsb", "v4l2"}:
            raise ValueError("physical source must be hsb or v4l2")
        sources = readiness.get("source_evidence")
        sources = sources if isinstance(sources, dict) else {}
        source_state = sources.get(source)
        source_state = source_state if isinstance(source_state, dict) else {}
        if source_state.get("detection_status") != "detected":
            raise ValueError(f"current {source} probe evidence is not detected")

        identity = self._identity(host_id)
        if not isinstance(identity, dict) or not isinstance(identity.get("device_uuid"), str):
            raise ValueError("current immutable device identity is unavailable")
        device_uuid = identity.get("device_uuid")
        with self._lock:
            experiments = [
                copy.deepcopy(exp) for exp in self.queue.get(host_id, [])
                if exp.get("id") in set(experiment_ids)
                and self._belongs_to_current(host_id, exp)
            ]
            rows = copy.deepcopy([
                row for row in self.results
                if row.get("host_id") == host_id
                and row.get("experiment_id") in set(experiment_ids)
                and self._belongs_to_current(host_id, row)
            ])
        if {exp.get("id") for exp in experiments} != set(experiment_ids):
            raise ValueError("both selected experiments must be registered to the current device")

        requested_contract = None
        effective_contract = None
        topology_evidence = {}
        metric_states = {key: set() for key in (
            "photon_to_memory", "sensor_readout", "critical_host_path")}
        graphics_states = set()
        evidence_rows = []
        current_environment = readiness_environment_sha256(readiness, source)

        for exp in experiments:
            repeats = exp.get("repeats")
            samples = exp.get("samples")
            if (type(repeats) is not int or not PHYSICAL_SOURCE_MIN_REPEATS <= repeats <= 20):
                raise ValueError(
                    f"experiment {exp.get('id')} requires {PHYSICAL_SOURCE_MIN_REPEATS}..20 "
                    "repeats")
            if (type(samples) is not int
                    or not PHYSICAL_SOURCE_MIN_SAMPLES <= samples <= 50_000):
                raise ValueError(
                    f"experiment {exp.get('id')} requires "
                    f"{PHYSICAL_SOURCE_MIN_SAMPLES}..50000 samples")
            if not isinstance(exp.get("config"), dict):
                raise ValueError(f"experiment {exp.get('id')} has a malformed request")
            config = canonicalize_run_request(exp.get("config") or {})
            wanted_source = {"roce": "hsb", "v4l2": "v4l2"}.get(config.get("source"))
            if wanted_source != source:
                raise ValueError(
                    f"experiment {exp.get('id')} does not request selected source {source}")
            if (config.get("load") or config.get("show_camera") or config.get("show_depth")
                    or config.get("mps") or (config.get("knobs") or "")):
                raise ValueError(
                    f"experiment {exp.get('id')} is not a viewer/load/scheduling-free baseline")
            if config.get("kernel", "roi") != "roi":
                raise ValueError(
                    f"experiment {exp.get('id')} must use the standard ROI critical workload")
            this_requested = self._physical_config(config)
            if requested_contract is None:
                requested_contract = this_requested
            elif this_requested != requested_contract:
                raise ValueError("single-process and distributed requests differ beyond topology")

            exp_rows = [row for row in rows if row.get("experiment_id") == exp.get("id")]
            if len(exp_rows) < repeats:
                raise ValueError(
                    f"experiment {exp.get('id')} has only {len(exp_rows)}/{repeats} result rows")
            selected_rows = exp_rows[-repeats:]
            if [row.get("repeat") for row in selected_rows] != list(range(1, repeats + 1)):
                raise ValueError(
                    f"experiment {exp.get('id')} latest results are not one complete repeat set")

            topology = None
            for row in selected_rows:
                if row.get("qualification_policy_version") != QUALIFICATION_POLICY_VERSION:
                    raise ValueError(
                        "physical result qualification policy is not current"
                    )
                if any(not isinstance(row.get(field), dict) for field in (
                        "effective_config", "clocks", "provenance", "activation", "spans",
                        "metric_diagnostics")):
                    raise ValueError("physical result contains malformed structured evidence")
                if row.get("device_uuid") != device_uuid:
                    raise ValueError("result device UUID does not match the current registry device")
                if row.get("samples_target") != samples:
                    raise ValueError("result sample target does not match its registered experiment")
                effective = row.get("effective_config") or {}
                row_request = row.get("requested_config", row.get("config"))
                if not isinstance(row_request, dict):
                    raise ValueError("physical result has a malformed requested configuration")
                row_request = canonicalize_run_request(row_request)
                if row_request != config:
                    raise ValueError(
                        "physical result request does not match its registered experiment")
                mismatches = effective_mismatches(row_request, {
                    "manifest_status": row.get("manifest_status"),
                    "manifest_error": row.get("manifest_error"),
                    "effective_config": effective,
                })
                if mismatches:
                    raise ValueError(
                        "physical result requested/effective mismatch: " + "; ".join(mismatches))
                row_topology = effective.get("topology")
                if row_topology not in {"single", "distributed"}:
                    raise ValueError("result has no supported effective topology")
                if topology is None:
                    topology = row_topology
                elif topology != row_topology:
                    raise ValueError("one experiment produced mixed effective topologies")
                if effective.get("effective_source") != source:
                    raise ValueError("result effective source does not match the validated source")
                if (source == "v4l2" and effective.get(
                        "v4l2_endpoint_fingerprint_sha256")
                        != source_state.get("endpoint_fingerprint_sha256")):
                    raise ValueError(
                        "V4L2 result endpoint does not match the current probed camera")
                if row.get("graphics_expected") != exp.get("graphics_expected"):
                    raise ValueError(
                        "physical result GDM expectation does not match its experiment")
                if type(row.get("graphics_enabled")) is not bool:
                    raise ValueError("physical result has no explicit graphics-enabled evidence")
                graphics_states.add(row["graphics_enabled"])
                this_effective = self._effective_physical_contract(effective)
                if effective_contract is None:
                    effective_contract = this_effective
                elif this_effective != effective_contract:
                    raise ValueError("physical results differ in effective settings beyond topology")

                current_row = copy.deepcopy(row)
                current_row["readiness"] = copy.deepcopy(readiness)
                invalid, experimental = _environment_reasons(current_row)
                if invalid or experimental:
                    raise ValueError(
                        f"experiment {exp.get('id')} repeat {row.get('repeat')} has "
                        "environmental qualification failures: "
                        + "; ".join(invalid + experimental)
                    )
                if source == "hsb":
                    offset = effective.get("ptp_offset_ns")
                    if (effective.get("ptp_locked") is not True or type(offset) is not int
                            or abs(offset) >= 10_000):
                        raise ValueError("HSB result lacks locked, bounded per-run PTP evidence")

                raw_digests, recomputed = self._raw_validation_evidence(row)
                qualifications = qualify_metrics(current_row)
                for metric_id in metric_states:
                    metric_states[metric_id].add(
                        (qualifications.get(metric_id) or {}).get("status"))
                host_status = (qualifications.get("critical_host_path") or {}).get("status")
                if host_status not in {"comparison-grade", "experimental"}:
                    raise ValueError("physical result has no valid Critical Host Path evidence")
                if source == "hsb" and (
                    (qualifications.get("sensor_readout") or {}).get("status")
                        != "comparison-grade"
                    or (qualifications.get("photon_to_memory") or {}).get("status")
                        != "experimental"
                ):
                    raise ValueError("HSB result does not preserve reviewed metric semantics")
                if source == "v4l2" and (
                    (qualifications.get("sensor_readout") or {}).get("status") != "unavailable"
                    or (qualifications.get("photon_to_memory") or {}).get("status")
                        != "unavailable"
                    or host_status != "comparison-grade"
                ):
                    raise ValueError("V4L2 result does not preserve reviewed metric semantics")

                projection = {
                    "device_uuid": row.get("device_uuid"),
                    "experiment_id": row.get("experiment_id"),
                    "repeat": row.get("repeat"),
                    "run_id": row.get("run_id"),
                    "captured_at": row.get("at"),
                    "requested_config": row.get("requested_config") or row.get("config") or {},
                    "effective_config": effective,
                    "manifest_status": row.get("manifest_status"),
                    "clocks": row.get("clocks") or {},
                    "graphics_enabled": row.get("graphics_enabled"),
                    "graphics_expected": row.get("graphics_expected"),
                    "graphics_attestation": row.get("graphics_attestation") or {},
                    "provenance": row.get("provenance") or {},
                    "capture_summary": recomputed,
                    "metric_qualifications": qualifications,
                    "raw_sha256": raw_digests,
                }
                evidence_rows.append({
                    **projection,
                    "row_sha256": canonical_sha256(projection),
                    "ptp": {
                        "locked": effective.get("ptp_locked"),
                        "offset_ns": effective.get("ptp_offset_ns"),
                        "warm_start": effective.get("ptp_warm_start"),
                    },
                })

            key = "single_process" if topology == "single" else "distributed"
            if key in topology_evidence:
                raise ValueError("selected experiments do not cover two distinct topologies")
            topology_evidence[key] = {
                "experiment_id": exp.get("id"),
                "repeats": repeats,
                "samples_per_repeat": samples,
            }

        if set(topology_evidence) != {"single_process", "distributed"}:
            raise ValueError("physical validation requires single-process and distributed results")
        if len(graphics_states) != 1:
            raise ValueError("graphics-enabled state differs across physical validation rows")
        metric_scope = {
            metric_id: (next(iter(statuses)) if len(statuses) == 1 else sorted(statuses))
            for metric_id, statuses in metric_states.items()
        }
        config_identity = {
            "requested": requested_contract,
            "effective": effective_contract,
        }
        return {
            "schema": PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
            "policy": PHYSICAL_SOURCE_POLICY,
            "policy_version": PHYSICAL_SOURCE_POLICY_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "device_uuid": device_uuid,
            "source": source,
            "environment_sha256": current_environment,
            "configuration_sha256": canonical_sha256(config_identity),
            "qualification_policy_version": QUALIFICATION_POLICY_VERSION,
            "catalog_sha256": canonical_sha256(descriptor_catalog.canonical_catalog()),
            "repository_commit": ((readiness.get("deployment_identity") or {})
                                  .get("git_revision")),
            "coverage": topology_evidence,
            "graphics_enabled": next(iter(graphics_states)),
            "metric_scope": metric_scope,
            "rows": evidence_rows,
            "metric_caveat": (
                "HSB source-timestamp to memory remains an experimental cross-clock "
                "observation; this validates the physical path, not that metric."
                if source == "hsb" else
                "V4L2 provides no source-side timestamp; source-to-memory and sensor-readout "
                "metrics remain unavailable."
            ),
        }

    # -- capture hookup ------------------------------------------------------------------------

    def capture_for(self, host_id, run_id):
        """The armed capture for this host, if it belongs to this run. Called per record."""
        cap = self._captures.get(host_id)
        if cap is None or cap.done:
            return None
        if cap.run_id != run_id:
            # The run changed underneath the capture -- someone restarted the app, or the driver's
            # own launch landed late. Blending two runs is exactly what the run_id guard exists to
            # prevent, so this set is thrown away rather than half-filled.
            cap.finish("run changed mid-capture")
            return None
        return cap

    # -- driver --------------------------------------------------------------------------------

    @staticmethod
    def _graphics_before(exp, st):
        """Build a pre-capture GDM observation without performing target I/O."""
        expected = exp.get("graphics_expected")
        observed = st.get("graphics_enabled")
        observed_at = st.get("graphics_observed_at")
        source = st.get("graphics_observation_source")
        attestation = {
            "schema": GRAPHICS_ATTESTATION_SCHEMA,
            "expected": expected,
            "before": observed,
            "before_observed_at": observed_at,
            "before_source": source,
            "capture_started_at": None,
            "capture_ended_at": None,
            "after": None,
            "after_observed_at": None,
            "after_source": None,
            "status": "unverified",
        }
        if type(expected) is not bool:
            attestation["status"] = "missing-expectation"
            return attestation, "experiment has no registered GDM expectation; re-register it"
        if type(observed) is not bool:
            attestation["status"] = "unknown-before"
            return attestation, "current GDM state is unknown"
        if (isinstance(observed_at, bool) or not isinstance(observed_at, (int, float))
                or not math.isfinite(observed_at)
                or not 0 <= time.time() - observed_at <= GRAPHICS_OBSERVATION_MAX_AGE):
            attestation["status"] = "stale-before"
            return attestation, "current GDM observation is stale"
        if source not in GRAPHICS_ATTESTATION_SOURCES:
            attestation["status"] = "unknown-source-before"
            return attestation, "current GDM observation has no verification source"
        if observed != expected:
            attestation["status"] = "mismatch-before"
            return attestation, (
                "current GDM state does not match the experiment expectation; "
                "set it explicitly and re-register"
            )
        attestation["status"] = "before-verified"
        return attestation, ""

    def _await_graphics_after(self, host_id, attestation, not_before):
        """Wait only on controller-local state for a new post-capture host-probe observation."""
        if attestation.get("status") != "before-verified":
            return attestation
        before_at = max(attestation["before_observed_at"], not_before)
        capture_ended_at = attestation.get("capture_ended_at")
        if (isinstance(capture_ended_at, bool)
                or not isinstance(capture_ended_at, (int, float))
                or not math.isfinite(capture_ended_at)):
            attestation["status"] = "missing-capture-end"
            return attestation
        expected = attestation["expected"]
        deadline = capture_ended_at + GRAPHICS_POST_OBSERVATION_TIMEOUT
        last = {}
        while not self._stop.is_set():
            last = self._host_state(host_id) or {}
            observed_at = last.get("graphics_observed_at")
            if (not isinstance(observed_at, bool)
                    and isinstance(observed_at, (int, float))
                    and math.isfinite(observed_at) and observed_at > before_at):
                observed = last.get("graphics_enabled")
                source = last.get("graphics_observation_source")
                attestation.update({
                    "after": observed,
                    "after_observed_at": observed_at,
                    "after_source": source,
                })
                if type(observed) is not bool:
                    attestation["status"] = "unknown-after"
                elif observed_at - capture_ended_at > GRAPHICS_POST_OBSERVATION_TIMEOUT:
                    attestation["status"] = "post-observation-too-late"
                elif source not in GRAPHICS_ATTESTATION_SOURCES:
                    attestation["status"] = "unknown-source-after"
                elif observed != expected:
                    attestation["status"] = "mismatch-after"
                else:
                    attestation["status"] = "verified"
                return attestation
            if time.time() >= deadline:
                break
            time.sleep(0.1)
        attestation["status"] = "post-observation-timeout"
        return attestation

    def start(self, host_ids, exp_ids=None):
        """Run the queues of `host_ids`, in the order given, as ONE run.

        `exp_ids` restricts it to a chosen subset (the Start Selected button); None means the whole
        queue of every host listed.

        One run rather than one per host, even when several machines are selected. They do not
        contend for anything physical, so parallel would be faster -- but a measurement you are not
        watching is a measurement nobody trusts, and two progress bars advancing at once is how a
        failed launch on machine B goes unnoticed while you read machine A. Sequential also keeps
        the operator's own laptop out of the picture: one ssh tail under load at a time.
        """
        wanted = None if exp_ids is None else {int(x) for x in exp_ids}
        with self._lock:
            if self.run and self.run.get("active"):
                return False, "a benchmark is already running"
            points = []
            for host_id in host_ids:
                for exp in self.queue.get(host_id, []):
                    if not self._belongs_to_current(host_id, exp):
                        continue
                    if wanted is not None and exp["id"] not in wanted:
                        continue
                    for r in range(exp["repeats"]):
                        points.append((host_id, exp, r + 1))
            if not points:
                return False, ("none of the selected experiments are still registered"
                               if wanted is not None else "no experiments registered")
            expected_identities = {}
            for host_id, exp, _repeat in points:
                expected_identities.setdefault(host_id, exp.get("device_uuid"))
            if self._operation_lease is not None:
                try:
                    lease = self._operation_lease(sorted({point[0] for point in points}))
                    lease.__enter__()
                    self._active_operation_lease = lease
                    changed = [
                        host_id for host_id, expected_uuid in expected_identities.items()
                        if expected_uuid != self._identity(host_id).get("device_uuid")
                    ]
                    if changed:
                        lease.__exit__(None, None, None)
                        self._active_operation_lease = None
                        return False, (
                            "benchmark target identity changed while acquiring its operation "
                            f"lease: {changed}; review and re-register the point"
                        )
                except Exception as exc:  # an external lease refusal is a normal conflict
                    if self._active_operation_lease is not None:
                        self._active_operation_lease.__exit__(None, None, None)
                        self._active_operation_lease = None
                    return False, str(exc)
            self.run = {"active": True, "host_id": points[0][0], "total": len(points), "index": 0,
                        "point": None, "repeat": 0, "phase": "starting", "captured": 0,
                        "target": 0, "started_at": time.time(), "message": "", "batch": []}
        self._stop.clear()
        try:
            threading.Thread(target=self._drive, args=(points,), daemon=True).start()
        except Exception:
            if self._active_operation_lease is not None:
                self._active_operation_lease.__exit__(*sys.exc_info())
                self._active_operation_lease = None
            with self._lock:
                self.run = None
            raise
        return True, ""

    def stop(self):
        self._stop.set()
        cap = self._captures.get((self.run or {}).get("host_id"))
        if cap:
            cap.finish("stopped by user", outcome="aborted")

    def _set(self, **kw):
        with self._lock:
            if self.run:
                self.run.update(kw)

    def _launch_checked(self, host_id, action, config):
        """Return ``(error, failure_state)`` for one exact launcher attempt.

        A request rejected by controller-side preflight has no remote command and therefore no
        log of its own.  Clear unchanged command/log identity from its failure snapshot rather
        than attributing the preceding successful run's evidence to this point.
        """
        before = dict(self._host_state(host_id) or {})
        try:
            outcome = self._launch(host_id, action, config)
        except Exception as exc:  # the driver records a point failure instead of dying
            error = f"launcher error: {type(exc).__name__}: {exc}"
        else:
            error = ""
            if isinstance(outcome, dict) and not outcome.get("ok", True):
                error = str(outcome.get("error") or "remote launcher rejected the action")
            elif outcome is False:
                error = "remote launcher rejected the action"
        if not error:
            return "", None
        failure_state = dict(self._host_state(host_id) or {})
        if (failure_state.get("last_launch_log_token")
                == before.get("last_launch_log_token")):
            failure_state["last_launch_log_token"] = None
            failure_state["last_launch_command"] = None
        return error, failure_state

    def _drive(self, points):
        # Which machines this run actually started. Owned here rather than inside _drive_inner so
        # the `finally` below can stop them WHATEVER happened -- see the note on that block.
        primed = set()
        try:
            self._drive_inner(points, primed)
        except Exception as exc:  # a crashed driver must not look like a finished one
            import traceback
            traceback.print_exc()
            self._set(phase="failed", message=f"driver error: {exc}")
        finally:
            for host_id in {p[0] for p in points}:
                self._captures.pop(host_id, None)
            # STOP EVERY MACHINE THIS RUN STARTED, on every exit path.
            #
            # This used to sit at the end of _drive_inner, after the point loop -- so it ran only
            # when the run finished normally. Every early return skipped it: a failed priming, a
            # user pressing Stop, an exception. The observed consequence was a device left running
            # after the driver had given up on a LATER host, which is the AI antagonist loading a
            # GPU indefinitely with nobody watching. That is the exact failure the loop was written
            # to prevent, defeated by where it was written.
            stop_errors = []
            for host_id in sorted(primed):
                stop_error, _ = self._launch_checked(host_id, "stop", {})
                if stop_error:
                    stop_errors.append(f"host {host_id}: {stop_error}")
            if stop_errors:
                # A completed capture is not a completed benchmark lifecycle if its workload may
                # still be consuming the measured device. Preserve any rows already committed,
                # but make the terminal status unambiguously failed while it is still active so a
                # waiter cannot observe success before teardown has been accounted for.
                with self._lock:
                    if self.run:
                        prior = (self.run.get("message")
                                 if self.run.get("phase") in ("failed", "stopped") else "")
                        teardown = "final device stop failed: " + "; ".join(stop_errors)
                        self.run.update(
                            phase="failed",
                            message=f"{prior}; {teardown}" if prior else teardown,
                        )
            # Runtime logs are diagnostics, never measurement input.  Fetch them only after every
            # point is complete and every target this queue started has received its final Stop.
            # This preserves the quiet-window contract and also avoids adding SSH/disk bursts
            # between adjacent points whose tails are meant to be comparable.
            try:
                with self._lock:
                    terminal_phase = (self.run or {}).get("phase", "done")
                    terminal_message = (self.run or {}).get("message", "")
                self._set(phase="collecting-logs",
                          message="measurements stopped; collecting runtime logs")
                self._collect_batch_runtime_logs()
                with self._lock:
                    if self.run and self.run.get("phase") == "collecting-logs":
                        self.run.update(phase=terminal_phase, message=terminal_message)
            except Exception as exc:
                # A missing diagnostic must be explicit but does not rewrite valid measurements.
                import traceback
                traceback.print_exc()
                self._mark_pending_logs_unavailable(
                    f"post-run log collection failed: {type(exc).__name__}: {exc}")
                with self._lock:
                    if self.run and self.run.get("phase") == "collecting-logs":
                        self.run.update(phase=terminal_phase, message=terminal_message)
            save_error = None
            try:
                # Keep the public run active through its final durable write. A status waiter that
                # observes inactive may immediately export or clear results, so publishing that
                # terminal bit before this write creates a real lifecycle race (and made test
                # cleanup intermittently remove the store while this thread was still writing).
                with self._lock:
                    self._save()
            except Exception as exc:  # preserve an explicit terminal failure for status/wait
                import traceback
                traceback.print_exc()
                save_error = exc
            finally:
                if self._active_operation_lease is not None:
                    self._active_operation_lease.__exit__(None, None, None)
                    self._active_operation_lease = None
                # Inactive means all target stops, persistence, and lease cleanup are complete.
                # No remote or durable work may follow this publication.
                with self._lock:
                    if self.run:
                        if save_error is not None:
                            persistence = f"final result persistence failed: {save_error}"
                            prior = (self.run.get("message")
                                     if self.run.get("phase") == "failed" else "")
                            self.run.update(
                                phase="failed",
                                message=f"{prior}; {persistence}" if prior else persistence,
                            )
                        self.run["active"] = False

    def _mark_pending_logs_unavailable(self, reason):
        bounded = str(reason or "runtime log unavailable")[-1000:]
        with self._lock:
            for row in (self.run or {}).get("batch", []):
                evidence = row.get("runtime_log") or {}
                if evidence.get("status") == "pending":
                    evidence["status"] = "unavailable"
                    evidence["reason"] = bounded

    def _collect_batch_runtime_logs(self):
        """Persist exact commands and full bounded logs for this batch after all target stops."""
        with self._lock:
            rows = list((self.run or {}).get("batch", []))
        by_token = {}
        for row in rows:
            evidence = row.get("runtime_log") or {}
            token = evidence.get("token")
            if evidence.get("status") == "pending" and re.fullmatch(
                    r"[0-9a-f]{32}", str(token or "")):
                by_token.setdefault(token, {
                    "host_id": row.get("host_id"),
                    "command": evidence.get("launch_command") or "",
                })

        completed = {}
        for token, request in sorted(by_token.items()):
            command = str(request["command"])
            command_bytes = command.encode("utf-8")
            if not command_bytes:
                outcome = {"ok": False, "error": "launch command is unavailable"}
            elif len(command_bytes) > MAX_RUNTIME_COMMAND_BYTES:
                outcome = {"ok": False, "error": "launch command exceeded safety bound"}
            elif self._collect_runtime_log is None:
                outcome = {"ok": False, "error": "runtime log collector is unavailable"}
            else:
                try:
                    outcome = self._collect_runtime_log(request["host_id"], token)
                except Exception as exc:
                    outcome = {"ok": False,
                               "error": f"{type(exc).__name__}: {exc}"}
            if not isinstance(outcome, dict):
                outcome = {"ok": False, "error": "runtime log collector returned invalid data"}

            command_name = f"logs/run-{token}.command.txt"
            update = {"status": "unavailable"}
            if command_bytes and len(command_bytes) <= MAX_RUNTIME_COMMAND_BYTES:
                update.update(
                    command_file=command_name,
                    command_sha256=hashlib.sha256(command_bytes).hexdigest(),
                    command_bytes=len(command_bytes),
                )
                _atomic_write(self.dir / command_name, command_bytes)
            payload = outcome.get("data")
            if outcome.get("ok") is True and isinstance(payload, bytes) \
                    and len(payload) <= MAX_RUNTIME_LOG_BYTES:
                log_name = f"logs/run-{token}.log"
                _atomic_write(self.dir / log_name, payload)
                update.update(
                    status="complete", log_file=log_name,
                    log_sha256=hashlib.sha256(payload).hexdigest(), log_bytes=len(payload),
                )
            else:
                update["reason"] = str(
                    outcome.get("error") or "runtime log was unavailable")[-1000:]
            completed[token] = update

        with self._lock:
            for row in rows:
                evidence = row.get("runtime_log") or {}
                token = evidence.get("token")
                if token in completed:
                    row["runtime_log"] = copy.deepcopy(completed[token])
                elif evidence.get("status") == "pending":
                    row["runtime_log"] = {
                        "status": "unavailable",
                        "reason": "launch did not provide a valid per-run log identity",
                    }

    def _drive_inner(self, points, primed):
        dead = set()   # hosts whose priming failed; their remaining points are skipped
        for i, (host_id, exp, repeat) in enumerate(points):
            if self._stop.is_set():
                self._set(phase="stopped", message="stopped by user")
                return
            # RESOLVED, not the stored label: the UI matches its live row against this
            # string, and an auto-labelled point stores "".
            self._set(host_id=host_id, index=i, point=self.display_label(host_id, exp),
                      repeat=repeat,
                      phase="launching", captured=0, target=exp["samples"], message="")

            # Every measured point is a WARM restart, including the first. A cold start does an
            # FPGA reset and PTP re-convergence on the sensor-bridge hosts; a warm one does not.
            # Mixing the two inside a matrix would make point 1 incomparable to the rest for no
            # benefit, so the first time we touch a machine we bring it up once, throw that run
            # away, and measure only warm restarts from then on. Once per HOST, not once per run:
            # a queue spanning three machines needs three primings, and using the first machine's
            # would leave the other two with a cold row at the top of their block.
            # A machine whose priming failed is skipped for the REST of the run, with a failure
            # row per point so the table says why rather than silently missing them.
            if host_id in dead:
                self._record_failure(host_id, exp, repeat,
                                     "skipped: this device never came up for its priming start",
                                     state_at_failure={})
                continue

            if host_id not in primed:
                primed.add(host_id)
                if not self._running(host_id):
                    self._set(phase="priming",
                              message="cold start (discarded) so every point is warm")
                    launch_error, failure_state = self._launch_checked(
                        host_id, "start", exp["config"])
                    if launch_error:
                        dead.add(host_id)
                        self._record_failure(host_id, exp, repeat,
                                             f"priming launch failed: {launch_error}",
                                             state_at_failure=failure_state)
                        continue
                    if not self._wait_live(host_id, None, LAUNCH_TIMEOUT_COLD):
                        # _wait_live also returns False when Stop interrupts it. On the final (or
                        # only) point, treating that as an ordinary launch failure lets the loop
                        # fall through to its unconditional "done" state and erase the user's
                        # stop. A stop is a run-level terminal state, not a failed result row.
                        if self._stop.is_set():
                            self._set(phase="stopped", message="stopped by user")
                            return
                        # SKIP THIS HOST, do not abandon the run.
                        #
                        # It used to `return`, which threw away every remaining point on every
                        # OTHER machine too -- so one unplugged webcam on the third device cost
                        # you the whole matrix, including hosts that were working perfectly. The
                        # warm-restart failure a few lines below has always recorded and carried
                        # on; priming simply never got the same treatment.
                        dead.add(host_id)
                        self._record_failure(
                            host_id, exp, repeat,
                            "the app never came up for the priming start")
                        continue
                    self._set(phase="launching", message="")
            prev_run = (self._host_state(host_id) or {}).get("run_id")
            launch_error, failure_state = self._launch_checked(
                host_id, "restart", exp["config"])
            if launch_error:
                self._record_failure(host_id, exp, repeat,
                                     f"restart launch failed: {launch_error}",
                                     state_at_failure=failure_state)
                continue
            if not self._wait_live(host_id, prev_run, LAUNCH_TIMEOUT_WARM):
                if self._stop.is_set():
                    self._set(phase="stopped", message="stopped by user")
                    return
                self._record_failure(host_id, exp, repeat, "the app never went live")
                continue

            st = self._host_state(host_id) or {}
            run_id = st.get("run_id")
            mismatches = effective_mismatches(exp["config"], st)
            if mismatches:
                self._record_failure(host_id, exp, repeat,
                                     "requested/effective mismatch: " + "; ".join(mismatches),
                                     state_at_failure=st)
                continue
            fps = run_fps(st, exp["config"])
            budget_ms = run_budget_ms(st, exp["config"])
            self._set(phase="settling")
            # The settle window is timed from the run's first record, which the aggregator already
            # tracks -- not from here, which would start the clock before the app has a pipeline.
            deadline = time.time() + SETTLE_SECONDS + 30
            while time.time() < deadline and not self._stop.is_set():
                started = (self._host_state(host_id) or {}).get("run_started_at")
                if started and (time.time() - started) >= SETTLE_SECONDS:
                    break
                time.sleep(0.25)
            if self._stop.is_set():
                self._set(phase="stopped", message="stopped by user")
                return

            # Re-read the controller-local host observation immediately before quiet mode. The
            # expectation was fixed when the experiment was registered; this proves the desktop
            # still matches it at the capture boundary without adding target I/O here.
            st = self._host_state(host_id) or {}
            graphics_attestation, graphics_error = self._graphics_before(exp, st)
            if self._graphics_attestation_required and graphics_error:
                self._record_failure(
                    host_id, exp, repeat,
                    f"GDM pre-capture attestation failed: {graphics_error}",
                    state_at_failure=st,
                    graphics_attestation=graphics_attestation,
                )
                continue

            # ---- QUIET CAPTURE -------------------------------------------------------------
            #
            # The live stream comes DOWN for the length of this window, and the samples are read
            # out of the run file afterwards.
            #
            # Measured, and the reason is not the one I expected: the continuous `tail -f` costs
            # the device ~0.10 ms on compute p50 and ~0.15 ms on p99 -- more than the 5 s host
            # probe, which barely touches those two. A benchmark point is precisely the run whose
            # numbers get quoted, so it is the one run that should not be streamed while it is
            # being taken. See AGENTS.md, "Measurement invariants".
            #
            # The app is already writing every record to disk. Nothing is lost but this host's
            # live chart, for the length of one point.
            self._set(phase="capturing")
            require_ai = bool(exp["config"].get("load") or exp["config"].get("show_depth"))
            effective_source = (st.get("effective_config") or {}).get("effective_source")
            cap = Capture(run_id, exp["samples"], budget_ms=budget_ms, require_ai=require_ai,
                          effective_source=effective_source)
            cap.fps = fps
            capture_timeout = capture_timeout_seconds(exp["samples"], fps)

            if not self._read_records:
                # LIVE CAPTURE, the original path. Kept for a Bench constructed without the quiet
                # hooks -- the unit tests, and anything embedding this module without an ssh way
                # to read a run file back.
                graphics_attestation["capture_started_at"] = time.time()
                if (graphics_attestation.get("status") == "before-verified"
                        and graphics_attestation["capture_started_at"]
                            - graphics_attestation["before_observed_at"]
                            > GRAPHICS_OBSERVATION_MAX_AGE):
                    graphics_attestation["status"] = "stale-at-capture-start"
                    self._record_failure(
                        host_id, exp, repeat,
                        "GDM pre-capture observation became stale at capture start",
                        state_at_failure=st,
                        graphics_attestation=graphics_attestation,
                    )
                    continue
                self._captures[host_id] = cap
                t_end = time.time() + capture_timeout
                while not cap.done and time.time() < t_end and not self._stop.is_set():
                    self._set(captured=len(cap.data["compute"]))
                    time.sleep(0.2)
                if not cap.done:
                    if require_ai and len(cap.data["compute"]) >= cap.target:
                        cap.finish(f"AI workload produced only {len(cap.data['ai'])}/"
                                   f"{cap.target} required samples")
                    else:
                        cap.finish("timed out before reaching the sample target")
                # The poll exits on `done`, set by the sample that COMPLETES the set -- without
                # this the bar freezes one short and reads 1999/2000 forever.
                self._set(captured=len(cap.data["compute"]))
                self._captures.pop(host_id, None)
                graphics_attestation["capture_ended_at"] = time.time()
                graphics_attestation = self._await_graphics_after(
                    host_id, graphics_attestation,
                    graphics_attestation["capture_ended_at"])
                self._record(
                    host_id, exp, repeat, run_id, cap, state_snapshot=st,
                    graphics_attestation=graphics_attestation,
                )
                if self._stop.is_set():
                    self._set(phase="stopped", message="stopped by user")
                    return
                continue

            # CLOCK STATE IS SNAPSHOTTED HERE, before the probe stands down.
            #
            # It is read at record time on the live path, but during a quiet window the probe is
            # not running, so that read returned {} -- silently dropping the clock-lock state, and
            # with it the UNLOCKED flag that says a row is not comparable with a locked one. A
            # dropped warning is worse than a missing number. The lock is a host setting rather
            # than a per-frame fact, so a value taken seconds earlier is the same value.
            clocks_at_start = dict((self._host_state(host_id) or {}).get("clocks") or {})
            recs = []
            quiet_ended_at = None
            graphics_capture_error = ""
            try:
                self._quiet_begin(host_id)
                graphics_attestation["capture_started_at"] = time.time()
                if (graphics_attestation.get("status") == "before-verified"
                        and graphics_attestation["capture_started_at"]
                            - graphics_attestation["before_observed_at"]
                            > GRAPHICS_OBSERVATION_MAX_AGE):
                    graphics_attestation["status"] = "stale-at-capture-start"
                    graphics_capture_error = (
                        "GDM pre-capture observation became stale while entering quiet mode"
                    )
                self._set(message="measurement in progress — live monitoring paused")
                # Exactly one SSH read. The collector-side callback waits on the target until the
                # file contains the requested post-settle count, then transfers both role files in
                # that same command. No repeated whole-file copies perturb the measured host.
                if not graphics_capture_error:
                    recs = self._read_run(host_id, exp["samples"], fps, capture_timeout)
                    graphics_attestation["capture_ended_at"] = time.time()
            finally:
                self._quiet_end(host_id)
                quiet_ended_at = time.time()
            self._set(message="")

            # Stop cancels the one quiet SSH read. That is an intentional user outcome, not an
            # unreadable-run failure. Record it distinctly before any readback or qualification
            # checks can translate the empty cancelled response into a red Failed row.
            if self._stop.is_set():
                self._record_failure(
                    host_id, exp, repeat, "stopped by user", state_at_failure=st,
                    graphics_attestation=graphics_attestation, outcome="aborted")
                self._set(phase="stopped", message="stopped by user")
                return

            if graphics_capture_error:
                self._record_failure(
                    host_id, exp, repeat, graphics_capture_error,
                    state_at_failure=st,
                    graphics_attestation=graphics_attestation,
                )
                continue

            graphics_attestation = self._await_graphics_after(
                host_id, graphics_attestation, quiet_ended_at)

            # Decode only after the post-capture observation. Large fixed-N files must not consume
            # the bounded 20-second GDM verification interval or keep collector probes quiet.
            cap = Capture(run_id, exp["samples"], budget_ms=budget_ms,
                          require_ai=require_ai, effective_source=effective_source)
            cap.fps = fps
            if recs:
                self._fill_from_records(cap, recs, exp["samples"], finish_short=False)
            self._set(captured=len(cap.data["compute"]))

            self._set(phase="reading")
            if not recs:
                self._record_failure(host_id, exp, repeat,
                                     "the run file could not be read back")
                continue
            post_state = self._host_state(host_id) or {}
            captured_run_id = recs.get("run_id") if isinstance(recs, dict) else run_id
            if captured_run_id != run_id:
                cap.finish("quiet capture returned evidence for a different run")
            if post_state.get("run_id") not in (None, run_id):
                cap.finish("run changed during quiet capture")
            if (post_state.get("run_id") == run_id
                    and (post_state.get("manifest_status") != st.get("manifest_status")
                         or post_state.get("effective_config") != st.get("effective_config"))):
                cap.finish("effective run manifest changed during quiet capture")
            if not cap.done:
                if require_ai and len(cap.data["compute"]) >= cap.target:
                    cap.finish(f"AI workload produced only {len(cap.data['ai'])}/"
                               f"{cap.target} required samples")
                else:
                    cap.finish("timed out before reaching the sample target")
            self._set(captured=len(cap.data["compute"]))
            self._record(host_id, exp, repeat, run_id, cap, clocks=clocks_at_start,
                         state_snapshot=st, graphics_attestation=graphics_attestation)
            if self._stop.is_set():
                self._set(phase="stopped", message="stopped by user")
                return

        # Stopping the devices is _drive's `finally`, not here: it has to happen on the paths that
        # never reach this line either.
        #
        # "done" even when a host was skipped -- the run DID finish, and the failures are rows in
        # the table with reasons on them. Calling the whole run failed because one device was
        # unplugged would misdescribe the other devices' results, which are perfectly good.
        note = (f"; {len(dead)} device(s) skipped — see the failed rows" if dead else "")
        self._set(phase="done", index=len(points),
                  message=f"finished; {len(primed)} device(s) stopped{note}")

    # -- quiet capture -------------------------------------------------------------------------
    #
    # Injected like `launch` and `host_state` so this module still touches no device and no ssh
    # directly, and the driver test can drive all of it with plain functions.

    def _quiet_begin(self, host_id):
        if self._quiet:
            acknowledged = self._quiet[0](host_id)
            if acknowledged is False:
                raise RuntimeError("live stream workers did not acknowledge quiet mode")

    def _quiet_end(self, host_id):
        if self._quiet:
            self._quiet[1](host_id)

    def _read_run(self, host_id, samples=None, fps=None, timeout=None):
        if not self._read_records:
            return []
        try:
            return self._read_records(host_id, samples=samples, fps=fps, timeout=timeout)
        except TypeError:
            return self._read_records(host_id)  # compatibility with small injected test callbacks

    @staticmethod
    def _fill_from_records(cap, recs, target, finish_short=True):
        """Turn raw wire records into the same Capture the live path would have produced.

        Canonical quiet input is already a post-settle, fixed-N role window anchored by one remote
        file-size snapshot.  Compatibility input containing a whole critical run instead discards
        SETTLE_SECONDS from its first t1 stamp.  AI evidence is accepted only with the canonical
        boundary marker because its role records intentionally contain no wall-clock timestamp.

        Field order is v3: frame_idx, t0, t1, tf, t2, ai, aux, tm. Spans are computed here exactly
        as the reader computes them, and a record missing a stamp contributes to no span rather
        than to a wrong one.
        """
        NS = 1e6
        windowed = False
        ai_prefix_records = 0
        if isinstance(recs, dict):
            errors = list(recs.get("errors") or [])
            if errors:
                cap.finish("invalid run files: " + "; ".join(str(e) for e in errors[:5]))
                return
            critical = list(recs.get("critical") or [])
            ai_records = list(recs.get("ai") or [])
            windowed = recs.get("capture_window") == "post-baseline-fixed-n"
            ai_prefix_records = recs.get("ai_prefix_records", 0)
        else:
            critical, ai_records = list(recs or []), []
        try:
            critical = metrics_wire.validate_critical_record_sequence(critical)
            ai_records = metrics_wire.validate_ai_record_sequence(ai_records)
        except ValueError as exc:
            cap.finish(f"invalid metric record: {exc}")
            return
        if type(ai_prefix_records) is not int or ai_prefix_records not in (0, 1):
            cap.finish("invalid AI capture-prefix metadata")
            return
        if cap.require_ai and windowed and ai_prefix_records != 1:
            cap.finish("AI capture has no first-accepted post-snapshot counter baseline")
            return
        if ai_prefix_records > len(ai_records):
            cap.finish("AI capture-prefix metadata exceeds the transferred evidence")
            return
        if cap.require_ai and ai_records and not windowed:
            cap.finish("AI run files lack an exact post-settle capture-boundary marker")
            return
        cap.raw_records = {"critical": critical, "ai": ai_records}
        cap.sample_window = ("post-settle-role-fixed-n" if windowed
                             else "run-start-plus-settle")
        cap.ai_evidence_prefix_records = ai_prefix_records
        stamped = [r for r in critical if r[2] > 0]
        if not stamped:
            return
        # The normal quiet reader snapshots both role-file sizes only after the settle wait and
        # transfers the next fixed-N records.  Older/injected readers can still provide a full run;
        # retain their explicit t1-based settle filter without confusing it with the canonical
        # post-baseline capture mode.
        cutoff = None if windowed else min(r[2] for r in stamped) + SETTLE_SECONDS * 1e9
        last_frame = None
        for r in stamped:
            if cutoff is not None and r[2] < cutoff:
                continue
            if cap.done:
                break
            frame_idx, s_t0, s_t1, s_tf, s_t2, s_ai, _aux, s_tm = r[:8]
            s_frame_prep_gpu = r[8] if len(r) > 8 else 0
            # v3 normally carries tf, but the decoder explicitly supports legacy emitters that
            # leave it at zero. Match the live path: in that case the complete t1->t2 host span is
            # compute instead of dropping an otherwise valid frame from the benchmark.
            compute = ((s_t2 - s_tf) / NS if (s_tf > 0 and s_t2 >= s_tf)
                       else ((s_t2 - s_t1) / NS if s_t1 > 0 and s_t2 >= s_t1 else None))
            if compute is None:
                continue
            prep = (s_tf - s_t1) / NS if (s_t1 > 0 and s_tf >= s_t1) else None
            # This crosses FPGA and host clocks. A negative observation is clock-offset evidence,
            # not a malformed duration, and the live path deliberately preserves it too.
            transport = (s_t1 - s_t0) / NS if s_t0 > 0 else None
            readout = ((s_tm - s_t0) / NS
                       if cap.effective_source == "hsb" and s_t0 > 0 and s_tm > 0 else None)
            ai = (s_ai / NS) if s_ai > 0 else None
            frame_prep_gpu = (s_frame_prep_gpu / NS) if s_frame_prep_gpu > 0 else None
            cap.feed(frame_idx, last_frame, compute, prep, transport, ai, s_t1 / 1e9,
                     readout=readout, frame_prep_gpu=frame_prep_gpu,
                     metric_diagnostics=timestamp_diagnostics(
                         s_t0, s_t1, s_tm, cap.effective_source))
            last_frame = frame_idx
        # AI is an independent, soft-real-time branch and is not joined to the critical stream by
        # frame index.  The canonical quiet reader snapshots both files after settle.  Critical
        # takes the next N records.  AI takes the first accepted record after that snapshot as an
        # excluded counter baseline, then the following N accepted latency samples.  The exact AI
        # admission interval therefore starts at that first post-snapshot acceptance (slightly
        # after the critical boundary) and may end later under load; its drop rate makes that
        # different duration/admission behavior explicit instead of hiding it behind 100% coverage.
        if ai_records:
            selected = ai_records[ai_prefix_records:ai_prefix_records + target]
            baseline = (int(ai_records[0][6]) if ai_prefix_records else
                        (int(selected[0][6]) if selected else None))
            boundary = ("first-accepted-post-snapshot" if ai_prefix_records
                        else "first-accepted-sample")
            for record in selected:
                if cap.done:
                    break
                cap.add_ai(record[5] / NS, cumulative_drops=int(record[6]),
                           baseline_drops=baseline, admission_window=boundary)
        # Only when the caller has stopped waiting. While a capture is still open this is
        # called repeatedly against a growing file, and finishing here would freeze the first
        # partial read as the result.
        if finish_short and not cap.done:
            cap.finish("the run ended before reaching the sample target")

    def _running(self, host_id):
        return (self._host_state(host_id) or {}).get("status") == "live"

    def _wait_live(self, host_id, prev_run, timeout):
        """Wait for a NEW run to be live. Keyed on run_id, not on status.

        Status alone is not enough: for the first seconds after a restart the previous run's file
        is still being tailed, so the host reports "live" while the data belongs to the run we are
        replacing. Requiring a different run_id is what makes the capture belong to this point.
        """
        end = time.time() + timeout
        while time.time() < end and not self._stop.is_set():
            st = self._host_state(host_id) or {}
            if st.get("status") == "live" and st.get("run_id") != prev_run:
                return True
            time.sleep(0.5)
        return False

    def _record(self, host_id, exp, repeat, run_id, cap, clocks=None, state_snapshot=None,
                graphics_attestation=None):
        # Bind the row to the manifest that was verified before capture. The live host can move to
        # another run while files are transferring; rereading it here would attach new provenance
        # to old samples.
        st = dict(state_snapshot) if state_snapshot is not None else (self._host_state(host_id) or {})
        identity = self._identity(host_id)
        row = {
            "host_id": host_id, "experiment_id": exp["id"], "label": exp["label"],
            "device_uuid": identity["device_uuid"], "host_name": identity["name"],
            # Carried so an auto-labelled row can be named at RENDER time, and so it
            # follows a later rename exactly as the queue entry does.
            "seq": exp.get("seq"),
            "repeat": repeat, "repeats": exp["repeats"], "run_id": run_id,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "config": exp["config"],  # legacy alias for requested_config
            "requested_config": exp["config"],
            "effective_config": dict(st.get("effective_config") or {}),
            "manifest_status": st.get("manifest_status", "embedding_unverified"),
            "manifest_error": st.get("manifest_error"),
            # Provenance that decides whether the row can be compared with another one at all. An
            # unlocked GPU makes a result incomparable, and that fact has to travel WITH the row --
            # by the time anyone reads the table, the machine's state has moved on.
            # `clocks` is passed in on the quiet path, where the probe that fills it is
            # deliberately suspended for the capture window.
            "clocks": (clocks if clocks is not None else (st.get("clocks") or {})),
            "source": st.get("source"), "gpu": st.get("gpu"),
            "graphics_expected": exp.get("graphics_expected"),
            "graphics_enabled": (
                graphics_attestation.get("before")
                if isinstance(graphics_attestation, dict)
                else st.get("graphics_enabled")
            ),
            "graphics_attestation": copy.deepcopy(graphics_attestation),
            "provenance": dict(st.get("provenance") or {}),
            "readiness": dict(st.get("readiness") or {}),
            "activation": dict(st.get("activation") or {}),
            "runtime_log": {
                "status": "pending",
                "token": st.get("last_launch_log_token"),
                "launch_command": st.get("last_launch_command") or "",
            },
            "wire_version": metrics_wire.VERSION,
        }
        row.update(cap.result())
        row["fps"] = getattr(cap, "fps", run_fps(st, exp["config"]))
        row["raw_files"] = self._persist_raw(run_id, getattr(cap, "raw_records", None))
        row["metric_qualifications"] = qualify_metrics(row)
        row["qualification"], row["qualification_reasons"] = qualify_result(row)
        row["qualification_policy_version"] = QUALIFICATION_POLICY_VERSION
        with self._lock:
            self.results.append(row)
            batch = None
            if self.run:
                batch = self.run.setdefault("batch", [])
                batch.append(row)
            try:
                self._save()
            except OSError:
                self.results.pop()
                if batch is not None:
                    batch.pop()
                for rel in row["raw_files"]:
                    try:
                        (self.dir / rel).unlink()
                    except OSError:
                        pass
                raise

    def _record_failure(self, host_id, exp, repeat, why, state_at_failure=None,
                        graphics_attestation=None, outcome="failed"):
        st = (state_at_failure if state_at_failure is not None
              else (self._host_state(host_id) or {}))
        identity = self._identity(host_id)
        with self._lock:
            row = {"host_id": host_id, "experiment_id": exp["id"], "label": exp["label"],
            "device_uuid": identity["device_uuid"], "host_name": identity["name"],
            # Carried so an auto-labelled row can be named at RENDER time, and so it
            # follows a later rename exactly as the queue entry does.
            "seq": exp.get("seq"),
                   "repeat": repeat, "repeats": exp["repeats"], "run_id": None,
                   "at": time.strftime("%Y-%m-%d %H:%M:%S"), "config": exp["config"],
                   "requested_config": exp["config"],
                   "effective_config": dict(st.get("effective_config") or {}),
                   "manifest_status": st.get("manifest_status", "unavailable"),
                   "manifest_error": st.get("manifest_error"),
                   "spans": {}, "gaps": 0, "deadline_miss_pct": None, "seconds": 0.0,
                   "samples_target": exp["samples"], "short": True, "aborted": why,
                   "outcome": "aborted" if outcome == "aborted" else "failed",
                   "clocks": {}, "source": None, "gpu": None,
                   "graphics_expected": exp.get("graphics_expected"),
                   "graphics_enabled": (
                       graphics_attestation.get("before")
                       if isinstance(graphics_attestation, dict) else None
                   ),
                   "graphics_attestation": copy.deepcopy(graphics_attestation),
                   "provenance": dict(st.get("provenance") or {}),
                   "readiness": dict(st.get("readiness") or {}), "raw_files": [],
                   "runtime_log": {
                       "status": "pending",
                       "token": st.get("last_launch_log_token"),
                       "launch_command": st.get("last_launch_command") or "",
                   }}
            row["metric_qualifications"] = qualify_metrics(row)
            row["qualification"], row["qualification_reasons"] = qualify_result(row)
            row["qualification_policy_version"] = QUALIFICATION_POLICY_VERSION
            self.results.append(row)
            batch = None
            if self.run:
                batch = self.run.setdefault("batch", [])
                batch.append(row)
            try:
                self._save()
            except OSError:
                self.results.pop()
                if batch is not None:
                    batch.pop()
                raise

    def _persist_raw(self, run_id, roles):
        """Persist one complete quiet-capture raw generation or fail without partial files."""
        if not roles:
            return []
        token = hashlib.sha256(str(run_id or time.time_ns()).encode()).hexdigest()[:24]
        prepared = []
        for role, records in sorted(roles.items()):
            if not records:
                continue
            if not re.fullmatch(r"[a-z0-9_-]{1,32}", str(role)):
                raise OSError(f"unsafe raw-evidence role {role!r}")
            try:
                payload = b"".join(metrics_wire.RECORD.pack(*r) for r in records)
            except struct.error as exc:
                raise OSError(
                    f"could not encode raw records for {run_id} role {role}: {exc}"
                ) from exc
            rel = Path("raw") / f"{token}-{role}-wire-v{metrics_wire.VERSION}.bin"
            prepared.append((rel, payload))
        paths = []
        try:
            for rel, payload in prepared:
                _atomic_write(self.dir / rel, payload)
                paths.append(str(rel).replace(os.sep, "/"))
        except OSError:
            for rel in paths:
                try:
                    (self.dir / rel).unlink()
                except OSError:
                    pass
            raise
        return paths

    # -- views ---------------------------------------------------------------------------------

    def status_snapshot(self, host_id=None):
        """Return a bounded, controller-local view of asynchronous benchmark progress.

        This deliberately does not call the host-state, identity, launch, or raw-record hooks.
        Agents can poll it during a quiet capture without creating target traffic or receiving the
        unbounded queue/result documents used by the browser and export paths.
        """
        with self._lock:
            queued = [
                experiment
                for queued_host, experiments in self.queue.items()
                if host_id is None or queued_host == host_id
                for experiment in experiments
            ]
            results = [
                row for row in self.results
                if host_id is None or row.get("host_id") == host_id
            ]
            if isinstance(self.run, dict):
                current = {
                    field: self.run.get(field) for field in (
                        "active", "phase", "host_id", "point", "repeat", "total",
                        "captured", "target", "started_at", "message",
                    )
                }
                batch_host_ids = [
                    row.get("host_id") for row in self.run.get("batch", [])
                    if isinstance(row, dict)
                ] if isinstance(self.run.get("batch"), list) else []
            else:
                current = None
                batch_host_ids = []

        planned_points = 0
        for experiment in queued:
            repeats = experiment.get("repeats")
            planned_points += repeats if type(repeats) is int and repeats > 0 else 0

        qualification_counts = {
            status: sum(row.get("qualification") == status for row in results)
            for status in ("comparison-grade", "experimental", "invalid")
        }
        qualification_counts["unknown"] = (
            len(results) - sum(qualification_counts.values())
        )

        run_status = None
        if current is not None:
            scope_completed = sum(
                host_id is None or batch_host_id == host_id
                for batch_host_id in batch_host_ids
            )

            def integer(field, default=0):
                value = current.get(field)
                return value if type(value) is int and value >= 0 else default

            started_at = current.get("started_at")
            if (isinstance(started_at, bool) or not isinstance(started_at, (int, float))
                    or not math.isfinite(started_at) or started_at < 0):
                started_at = None
            current_host = current.get("host_id")
            if type(current_host) is not int or not 1 <= current_host <= 255:
                current_host = None
            run_status = {
                "active": current.get("active") is True,
                "phase": str(current.get("phase") or "unknown")[:64],
                "current_host_id": current_host,
                "point": str(current.get("point") or "")[:STATUS_POINT_MAX_CHARS],
                "repeat": integer("repeat"),
                "total_points": integer("total"),
                "completed_points": len(batch_host_ids),
                "scope_completed_points": scope_completed,
                "captured": integer("captured"),
                "target": integer("target"),
                "started_at": started_at,
                "message": str(current.get("message") or "")[:STATUS_MESSAGE_MAX_CHARS],
            }

        return {
            "host_id": host_id,
            "active": bool(run_status and run_status["active"]),
            "phase": run_status["phase"] if run_status else "idle",
            "run": run_status,
            "queue": {
                "experiments": len(queued),
                "planned_points": planned_points,
            },
            "results": {
                "total": len(results),
                **qualification_counts,
                "aborted": sum(_result_outcome(row) == "aborted" for row in results),
                "failed": sum(_result_outcome(row) == "failed" for row in results),
                "legacy_unverified": sum(bool(row.get("legacy_unverified")) for row in results),
            },
        }

    def snapshot(self, host_id):
        with self._lock:
            run = dict(self.run) if self.run and self.run.get("host_id") == host_id else None
            if run:
                run.pop("batch", None)
            return {
                "queue": [e for e in self.queue.get(host_id, [])
                          if self._belongs_to_current(host_id, e)],
                "run": run,
                "results": [r for r in self.results if r["host_id"] == host_id and
                            (self._belongs_to_current(host_id, r) or r.get("legacy_unverified"))],
                "settle_s": SETTLE_SECONDS,
                "default_samples": DEFAULT_SAMPLES,
            }

    def export_rows(self, host_id=None):
        """Return one immutable, qualified and redacted result generation for an export.

        Export handlers must never walk ``self.results`` directly: capture completion, clear, and
        import all replace or append to that list.  Taking the deep copy while holding the bench
        lock gives every member of a JSON/CSV/bundle response the same closed generation without
        holding the lock during ZIP compression or disk I/O.
        """
        with self._lock:
            snapshot = copy.deepcopy([
                row for row in self.results
                if host_id is None or row.get("host_id") == host_id
            ])

        return self._export_rows_from_snapshot(snapshot)

    def _export_rows_from_snapshot(self, snapshot):
        """Qualify/redact one already closed row generation."""

        # Resolve the current display name once per device for this generation.  In particular,
        # do not let a concurrent registry rename make CSV labels disagree with JSON host_name.
        host_names = {}
        for row in snapshot:
            runtime_log = row.get("runtime_log")
            if isinstance(runtime_log, dict):
                # Exact, potentially identifying content is carried by checksum-bound diagnostic
                # files in the bundle. JSON/CSV exports keep only portable binding metadata.
                runtime_log.pop("token", None)
                runtime_log.pop("launch_command", None)
            hid = row.get("host_id")
            if hid not in host_names:
                try:
                    host_names[hid] = self._host_name(hid)
                except Exception:
                    host_names[hid] = row.get("host_name") or f"host {hid}"
            row["host_name"] = host_names[hid]
        return [self._redact(self._with_qualification(row)) for row in snapshot]

    def _bundle_snapshot(self, host_id=None):
        """Close result rows and every referenced evidence byte string under one lock."""
        with self._lock:
            snapshot = copy.deepcopy([
                row for row in self.results
                if host_id is None or row.get("host_id") == host_id
            ])
            raw_payloads = {}
            raw_payload_bytes = 0
            diagnostic_payloads = {}
            raw_root_unresolved = self.dir / "raw"
            if raw_root_unresolved.is_symlink():
                raise ValueError("raw evidence directory must not be a symbolic link")
            raw_root = raw_root_unresolved.resolve()
            for row in snapshot:
                raw_files = row.get("raw_files") or []
                if (not isinstance(raw_files, list)
                        or any(not isinstance(rel, str) for rel in raw_files)):
                    raise ValueError("result row has malformed raw evidence paths")
                for rel in raw_files:
                    path = Path(rel)
                    if (path.is_absolute() or len(path.parts) != 2 or path.parts[0] != "raw"
                            or ".." in path.parts):
                        raise ValueError(f"result row has unsafe raw evidence path {rel!r}")
                    unresolved = self.dir / path
                    if unresolved.is_symlink():
                        raise ValueError(f"raw evidence {rel!r} must not be a symbolic link")
                    candidate = unresolved.resolve()
                    try:
                        candidate.relative_to(raw_root)
                    except ValueError as exc:
                        raise ValueError("raw evidence escapes the benchmark store") from exc
                    if not candidate.is_file():
                        raise ValueError(f"referenced raw evidence {rel!r} is missing")
                    size = candidate.stat().st_size
                    if size <= 0 or size > MAX_BUNDLE_RAW_FILE_BYTES:
                        raise ValueError(
                            f"raw evidence file {candidate.name} has an invalid bundle size")
                    payload = candidate.read_bytes()
                    if len(payload) != size or len(payload) > MAX_BUNDLE_RAW_FILE_BYTES:
                        raise ValueError(f"raw evidence {rel!r} changed while it was read")
                    logical_name = "raw/" + candidate.name
                    prior = raw_payloads.get(logical_name)
                    if prior is None:
                        if (raw_payload_bytes + len(payload)
                                > MAX_BUNDLE_UNCOMPRESSED_BYTES
                                - RESULT_BUNDLE_METADATA_RESERVE_BYTES):
                            raise ValueError(
                                "raw evidence leaves insufficient room in the 256 MiB bundle"
                            )
                        raw_payloads[logical_name] = payload
                        raw_payload_bytes += len(payload)
                    elif prior != payload:
                        raise ValueError("raw evidence bundle names collide")

                runtime_log = row.get("runtime_log") or {}
                if not isinstance(runtime_log, dict):
                    raise ValueError("result row has malformed runtime-log evidence")
                for field, sha_field, bytes_field, maximum in (
                        ("log_file", "log_sha256", "log_bytes", MAX_RUNTIME_LOG_BYTES),
                        ("command_file", "command_sha256", "command_bytes",
                         MAX_RUNTIME_COMMAND_BYTES)):
                    rel = runtime_log.get(field)
                    if rel is None:
                        continue
                    path = Path(str(rel))
                    if (path.is_absolute() or len(path.parts) != 2 or path.parts[0] != "logs"
                            or ".." in path.parts):
                        raise ValueError(f"result row has unsafe runtime diagnostic {rel!r}")
                    root_unresolved = self.dir / "logs"
                    if root_unresolved.is_symlink():
                        raise ValueError("runtime diagnostics directory must not be a symbolic link")
                    unresolved = self.dir / path
                    if unresolved.is_symlink():
                        raise ValueError(f"runtime diagnostic {rel!r} must not be a symbolic link")
                    candidate = unresolved.resolve()
                    try:
                        candidate.relative_to(root_unresolved.resolve())
                    except ValueError as exc:
                        raise ValueError("runtime diagnostic escapes benchmark store") from exc
                    if not candidate.is_file():
                        raise ValueError(f"referenced runtime diagnostic {rel!r} is missing")
                    size = candidate.stat().st_size
                    if size < 0 or size > maximum or runtime_log.get(bytes_field) != size:
                        raise ValueError(f"runtime diagnostic {rel!r} has an invalid size")
                    payload = candidate.read_bytes()
                    digest = hashlib.sha256(payload).hexdigest()
                    if len(payload) != size or runtime_log.get(sha_field) != digest:
                        raise ValueError(f"runtime diagnostic {rel!r} failed its row binding")
                    prior = diagnostic_payloads.get(str(path))
                    if prior is not None and prior != payload:
                        raise ValueError("runtime diagnostic bundle names collide")
                    diagnostic_payloads[str(path)] = payload
        return self._export_rows_from_snapshot(snapshot), raw_payloads, diagnostic_payloads

    def csv(self, host_id=None, *, rows=None):
        # Apply the same recursive policy as JSON and bundle exports before flattening. Config and
        # provenance columns are user/extensible data, so assuming they can never grow an address
        # field would make CSV the accidental unredacted export.
        rows = self.export_rows(host_id) if rows is None else rows
        cols = ["at", "host_id", "host", "device_uuid", "label", "repeat", "run_id",
                "outcome", "aborted",
                "manifest_status", "qualification", "qualification_policy_version",
                "qualification_reasons",
                "fps", "samples_target", "short",
                "gaps", "deadline_miss_pct", "budget_ms", "seconds",
                "ai_samples_required", "ai_coverage_pct", "ai_admission_drops",
                "ai_input_attempts", "ai_admission_drop_pct", "ai_acceptance_pct",
                "ai_admission_window", "ai_cumulative_drops_start",
                "ai_cumulative_drops_end", "ai_evidence_prefix_records", "sample_window",
                "clocks_locked",
                "clocks_sm_mhz", "source", "gpu", "graphics_expected",
                "graphics_enabled", "graphics_attestation_status",
                "graphics_before", "graphics_before_observed_at", "graphics_before_source",
                "graphics_capture_started_at", "graphics_capture_ended_at",
                "graphics_after", "graphics_after_observed_at", "graphics_after_source",
                "runtime_attestation_status", "runtime_attestation_differences",
                "scheduling_requested", "scheduling_effective", "branch_flow_counters",
                "os_scheduling_evidence"]
        cfg_keys = sorted({k for r in rows for k in (r.get("config") or {})})
        cols += [f"cfg_{k}" for k in cfg_keys]
        metric_stats = {
            metric["state_field"]: tuple(dict.fromkeys(("n", *metric["aggregations"])))
            for metric in SPAN_METRICS
        }
        cols += [f"{span}_{key}" for span in SPANS for key in metric_stats[span]]
        cols += [name for metric in SPAN_METRICS for name in (
            f"{metric['state_field']}_qualification",
            f"{metric['state_field']}_qualification_reasons",
            f"{metric['state_field']}_diagnostics",
        )]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            flat = {c: r.get(c) for c in cols}
            flat["host"] = r.get("host_name") or f"host {r.get('host_id')}"
            # A CSV has no render step, so an auto-labelled row has to be NAMED here or it exports
            # as an empty cell. Resolved through the same helper the UI and the progress line use,
            # so a spreadsheet and the dashboard cannot disagree about what a point is called.
            flat["label"] = (r.get("label") or
                             f"{flat['host']}-{r.get('seq') or 1}")
            flat["clocks_locked"] = (r.get("clocks") or {}).get("locked")
            flat["clocks_sm_mhz"] = (r.get("clocks") or {}).get("sm_mhz")
            graphics_attestation = r.get("graphics_attestation") or {}
            flat["graphics_attestation_status"] = graphics_attestation.get("status")
            flat["graphics_before"] = graphics_attestation.get("before")
            flat["graphics_before_observed_at"] = graphics_attestation.get(
                "before_observed_at")
            flat["graphics_before_source"] = graphics_attestation.get("before_source")
            flat["graphics_capture_started_at"] = graphics_attestation.get(
                "capture_started_at")
            flat["graphics_capture_ended_at"] = graphics_attestation.get(
                "capture_ended_at")
            flat["graphics_after"] = graphics_attestation.get("after")
            flat["graphics_after_observed_at"] = graphics_attestation.get(
                "after_observed_at")
            flat["graphics_after_source"] = graphics_attestation.get("after_source")
            effective = r.get("effective_config") or {}
            flat["runtime_attestation_status"] = effective.get("runtime_attestation_status")
            for field in ("runtime_attestation_differences", "scheduling_requested",
                          "scheduling_effective", "branch_flow_counters",
                          "os_scheduling_evidence"):
                flat[field] = json.dumps(effective.get(field), sort_keys=True,
                                         separators=(",", ":"))
            flat["qualification_reasons"] = "; ".join(r.get("qualification_reasons") or [])
            for k in cfg_keys:
                value = (r.get("config") or {}).get(k)
                flat[f"cfg_{k}"] = (json.dumps(value, sort_keys=True, separators=(",", ":"))
                                     if isinstance(value, (dict, list)) else value)
            for s in SPANS:
                st = (r.get("spans") or {}).get(s) or {}
                for k in metric_stats[s]:
                    flat[f"{s}_{k}"] = st.get(k)
            for metric in SPAN_METRICS:
                field = metric["state_field"]
                qualification = (r.get("metric_qualifications") or {}).get(metric["id"]) or {}
                flat[f"{field}_qualification"] = qualification.get("status")
                flat[f"{field}_qualification_reasons"] = "; ".join(
                    qualification.get("reasons") or [])
                flat[f"{field}_diagnostics"] = json.dumps(
                    qualification.get("diagnostics") or {}, sort_keys=True,
                    separators=(",", ":"))
            w.writerow({key: csv_safe_cell(value) for key, value in flat.items()})
        return buf.getvalue()

    def _redact(self, value):
        """Remove structured and known textual controller/SSH addressing recursively."""
        secret_keys = {"alias", "address", "ip", "host_address", "ssh_host", "hostname"}
        if isinstance(value, dict):
            return {k: self._redact(v) for k, v in value.items()
                    if str(k).lower() not in secret_keys}
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        if isinstance(value, str):
            # IPv4 literals commonly leak through launcher error strings even when every address
            # field is removed. Registered SSH aliases/IPv6 values come from the injected current
            # registry vocabulary and are replaced only at token boundaries.
            text = re.sub(
                r"(?<![0-9])(?:25[0-5]|2[0-4][0-9]|1?[0-9]{1,2})"
                r"(?:\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]{1,2})){3}(?![0-9])",
                "[redacted-address]", value)
            try:
                terms = {str(term) for term in self._sensitive_values() if str(term)}
            except Exception:
                terms = set()
            for term in sorted(terms, key=len, reverse=True):
                text = re.sub(r"(?<![A-Za-z0-9_.-])" + re.escape(term)
                              + r"(?![A-Za-z0-9_.-])", "[redacted-host]", text,
                              flags=re.IGNORECASE)
            return text
        return value

    def result_bundle(self, host_id=None):
        """Return a provenance-complete, redacted ZIP for sharing with colleagues."""
        rows, raw_payloads, diagnostic_payloads = self._bundle_snapshot(host_id)
        created_unix_s = int(time.time())
        files = {}
        files["summary.json"] = (json.dumps(rows, indent=2, sort_keys=True) + "\n").encode()
        archive_root = time.strftime(
            "determinism-lab-result-bundle-%Y%m%dT%H%M%SZ-", time.gmtime(created_unix_s)
        ) + hashlib.sha256(files["summary.json"]).hexdigest()[:12]
        files["summary.csv"] = self.csv(rows=rows).encode()
        files["metric_schema.json"] = (json.dumps({
            "wire_version": metrics_wire.VERSION,
            "runtime_scheduling_contract": "determinism-lab/scheduling/v1",
            "qualification_policy_version": QUALIFICATION_POLICY_VERSION,
            "record_size": metrics_wire.RECORD_SIZE,
            "record_fields": ["frame_idx", "t0_ns", "t1_ns", "tf_ns", "t2_ns",
                              "ai_ns", "aux", "tm_ns", "frame_prep_gpu_ns"],
            "span_metrics": list(SPAN_METRICS),
            "state_fields": list(SPANS),
            "stored_units": {span: "ms" for span in SPANS},
            "metric_qualification_statuses": [
                "comparison-grade", "experimental", "invalid", "unavailable"],
            "minimum_samples_for_p99": MIN_P99_SAMPLES,
            "quality_fields": {
                "gaps": "missing critical-path frame indices inside the fixed-N window",
                "deadline_miss_pct": "accepted critical host paths over the effective deadline",
                "ai_admission_drops": (
                    "native cumulative admission-counter delta across the AI evidence window"),
                "ai_input_attempts": "accepted AI samples plus AI admission drops",
                "ai_admission_drop_pct": "100 * AI admission drops / AI input attempts",
                "ai_acceptance_pct": "100 * accepted AI samples / AI input attempts",
            },
        }, indent=2, sort_keys=True) + "\n").encode()
        files["catalog/catalog.json"] = (
            json.dumps(descriptor_catalog.canonical_catalog(), indent=2, sort_keys=True) + "\n"
        ).encode()
        files["catalog/dependency-lock.json"] = descriptor_catalog.dependency_lock_bytes()

        readiness_snapshots = []
        physical_evidence_files = []
        readiness_evidence_bindings = []
        exported_host_ids = ({host_id} if host_id is not None
                             else {row.get("host_id") for row in rows})
        for current_host_id in sorted(value for value in exported_host_ids
                                      if type(value) is int):
            current = self._current_readiness(current_host_id) or {}
            device_uuid = current.get("device_uuid")
            readiness = current.get("readiness")
            if not device_uuid or not isinstance(readiness, dict):
                continue
            token = hashlib.sha256(str(device_uuid).encode("utf-8")).hexdigest()[:24]
            current_name = f"readiness/{token}/current.json"
            files[current_name] = (json.dumps(self._redact({
                "device_uuid": device_uuid,
                "target_fingerprint_sha256": current.get("target_fingerprint_sha256"),
                "readiness": readiness,
            }), indent=2, sort_keys=True) + "\n").encode()
            readiness_snapshots.append(current_name)
            physical_by_source = current.get("physical_evidence_by_source") or {}
            physical_bytes_by_source = current.get(
                "physical_evidence_bytes_by_source") or {}
            sources = readiness.get("source_evidence")
            selected_source = readiness.get("selected_source")
            if (not physical_by_source and isinstance(
                    current.get("physical_evidence"), dict)
                    and selected_source in {"hsb", "v4l2"}):
                physical_by_source = {
                    selected_source: current["physical_evidence"],
                }
                physical_bytes_by_source = {
                    selected_source: current.get("physical_evidence_bytes"),
                }
            source_state = sources.get(selected_source) if isinstance(sources, dict) else None
            validation = (source_state or {}).get("validation") if isinstance(
                source_state, dict) else None
            validation_ready = (
                selected_source in {"hsb", "v4l2"}
                and isinstance(validation, dict)
                and validation.get("status") == "ready"
            )
            scope_ready = readiness.get("qualification_scope") == "physical_and_synthetic"
            if validation_ready != scope_ready:
                raise ValueError("current physical readiness claim is inconsistent")
            ready_sources = {
                source for source in ("hsb", "v4l2")
                if isinstance((sources or {}).get(source), dict)
                and isinstance(sources[source].get("validation"), dict)
                and sources[source]["validation"].get("status") == "ready"
            } if isinstance(sources, dict) else set()
            if (not isinstance(physical_by_source, dict)
                    or set(physical_by_source) != ready_sources
                    or not isinstance(physical_bytes_by_source, dict)
                    or set(physical_bytes_by_source) != ready_sources):
                raise ValueError(
                    "current physical readiness has no verified evidence artifact "
                    "for one or more ready sources")
            for source in sorted(ready_sources):
                physical = physical_by_source[source]
                source_state = sources[source]
                validation = source_state.get("validation") or {}
                evidence_name = (
                    f"readiness/{token}/physical-source-evidence-{source}.json")
                evidence_payload = physical_bytes_by_source[source]
                if not isinstance(evidence_payload, bytes):
                    evidence_payload = (
                        json.dumps(physical, indent=2, sort_keys=True) + "\n"
                    ).encode()
                try:
                    decoded_physical = json.loads(evidence_payload)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("current physical evidence bytes are invalid JSON") from exc
                if decoded_physical != physical:
                    raise ValueError("current physical evidence bytes disagree with parsed evidence")
                evidence_sha256 = hashlib.sha256(evidence_payload).hexdigest()
                if (validation.get("status") != "ready"
                        or validation.get("evidence_sha256") != evidence_sha256):
                    raise ValueError(
                        "current readiness does not bind the exact physical evidence bytes"
                    )
                files[evidence_name] = evidence_payload
                physical_evidence_files.append(evidence_name)
                readiness_evidence_bindings.append({
                    "device_uuid": device_uuid,
                    "source": source,
                    "current_readiness": current_name,
                    "physical_evidence": evidence_name,
                    "evidence_sha256": evidence_sha256,
                })

        run_sidecars = []
        for index, row in enumerate(rows):
            effective = row.get("effective_config") or {}
            if not effective:
                continue
            token = hashlib.sha256(
                (str(row.get("device_uuid")) + "\0" + str(row.get("run_id")) + "\0"
                 + str(index)).encode()).hexdigest()[:24]
            name = f"runs/{token}/effective-sidecar.json"
            files[name] = (json.dumps({
                "manifest_status": row.get("manifest_status"),
                "manifest_error": row.get("manifest_error"),
                "effective_config": effective,
                "provenance": row.get("provenance") or {},
            }, indent=2, sort_keys=True) + "\n").encode()
            run_sidecars.append(name)

        copied_raw = []
        bundle_bytes = sum(len(data) for data in files.values())
        for name, payload in sorted(raw_payloads.items()):
            if bundle_bytes + len(payload) > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                raise ValueError("result bundle exceeds the 256 MiB uncompressed limit")
            files[name] = payload
            bundle_bytes += len(payload)
            copied_raw.append(name)
        copied_diagnostics = []
        for name, payload in sorted(diagnostic_payloads.items()):
            if bundle_bytes + len(payload) > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                raise ValueError("result bundle exceeds the 256 MiB uncompressed limit")
            files[name] = payload
            bundle_bytes += len(payload)
            copied_diagnostics.append(name)
        validated_engine_build_snapshots = any(
            (row.get("readiness") or {}).get("status") == "ready"
            and isinstance(identity, dict) and isinstance(identity.get("build"), dict)
            and bool(identity["build"])
            for row in rows
            for identity in ((row.get("readiness") or {}).get("engine_identities") or {}).values()
        )
        manifest = {
            "schema": "determinism-lab/result-bundle/v4",
            "archive_root": archive_root,
            "created_unix_s": created_unix_s,
            "result_count": len(rows),
            "qualification_policy_version": QUALIFICATION_POLICY_VERSION,
            "qualification_counts": {
                value: sum(row.get("qualification") == value for row in rows)
                for value in ("comparison-grade", "experimental", "invalid")
            },
            "metric_qualification_counts": {
                status: sum(
                    qualification.get("status") == status
                    for row in rows
                    for qualification in (row.get("metric_qualifications") or {}).values())
                for status in ("comparison-grade", "experimental", "invalid", "unavailable")
            },
            "device_uuids": sorted({r.get("device_uuid") for r in rows
                                    if r.get("device_uuid")}),
            "wire_version": metrics_wire.VERSION,
            "raw_files": sorted(copied_raw),
            "runtime_diagnostics": sorted(copied_diagnostics),
            "runtime_log_counts": {
                status: sum((row.get("runtime_log") or {}).get("status") == status
                            for row in rows)
                for status in ("complete", "unavailable")
            },
            "effective_sidecars": sorted(run_sidecars),
            "catalog_snapshots": ["catalog/catalog.json", "catalog/dependency-lock.json"],
            "catalog_snapshot_sha256": {
                name: hashlib.sha256(files[name]).hexdigest()
                for name in ("catalog/catalog.json", "catalog/dependency-lock.json")
            },
            "current_readiness_snapshots": sorted(readiness_snapshots),
            "physical_source_evidence": sorted(physical_evidence_files),
            "readiness_evidence_bindings": sorted(
                readiness_evidence_bindings,
                key=lambda binding: (binding["device_uuid"], binding["source"]),
            ),
            "raw_omission": (None if copied_raw else
                             "raw records predate local capture or the run failed before capture"),
            "engine_build_metadata": {
                "original_device_files_included": False,
                "validated_onboarding_snapshots_included": validated_engine_build_snapshots,
                "snapshot_location": (
                    "summary.json rows[].readiness.engine_identities.<model>.build"
                ),
                "run_binding_location": (
                    "runs/*/effective-sidecar.json effective_config.engine_path and "
                    "effective_config.engine_sha256"
                ),
                "note": (
                    "Export performs no target I/O. Parsed TensorRT build metadata was captured "
                    "and validated during onboarding when present; original byte-for-byte target "
                    ".build.json files are not embedded."
                ),
            },
            "legacy_unverified_results": sum(bool(r.get("legacy_unverified")) for r in rows),
            "redaction": {
                "policy": ("structured network-address/SSH fields, IPv4 literals, and current "
                           "registered aliases/addresses are replaced"),
                "limitation": ("free-form labels or remote errors may contain identifying text "
                               "that is not a current registered alias; review before external sharing"),
            },
        }
        files["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
        raw_note = manifest["raw_omission"] or (
            f"Raw wire-v{metrics_wire.VERSION} records are included under raw/."
        )
        files["README.txt"] = (f"""Determinism Lab result bundle
================================

Schema: determinism-lab/result-bundle/v4
Wire version: {metrics_wire.VERSION}

Safe verification (before extracting):
  Treat this ZIP and every member as untrusted data. Do not execute code from a result bundle.
  From a trusted checkout of the Determinism Lab release, run:
    <python> scripts/bundle_tail_report.py <this-bundle.zip>
  That repository-local verifier applies bounded ZIP, checksum, readiness-evidence, and raw-record
  validation and prints the outer bundle SHA-256 for handoff comparison.

Archive layout:
  Every member is contained by the single top-level directory recorded as archive_root in
  manifest.json. SHA256SUMS is data for the trusted repository verifier; it detects member
  corruption but is not an independent signature or proof of who created the bundle.

Qualification:
  Start with each row's metric_qualifications object: every metric has its own status, reasons,
  sample count, target, interpretation, and any timestamp diagnostics. The row qualification is
  the strict aggregate of the metrics expected for that run. "comparison-grade" requires a
  verified effective sidecar, complete fixed-N critical and requested-AI samples, no abort,
  operationally ready device evidence, a clean Git deployment, and locked GPU clocks.
  "experimental" is a structurally valid measurement missing an environmental qualification;
  "invalid" is incomplete, aborted, short, or lacks verified provenance. Legacy rows are preserved
  for inspection and never promoted to comparison-grade.

Timestamp interpretation:
  HSB Source Timestamp -> Memory (t1-t0) is always an experimental cross-clock timestamp
  observation. PTP lock/offset evidence does not establish the host receiver event semantics and
  never promotes it to comparison-grade latency. HSB Sensor Readout (tm-t0) uses one FPGA clock and
  can be comparison-grade. V4L2 has neither metric; synthetic Source Timestamp -> Memory is a
  same-anchor elapsed observation, while physical Sensor Readout is unavailable. HSB asserts only
  the same-FPGA-clock ordering t0<=tm. The signs of t1-t0 and t1-tm are retained as cross-clock
  diagnostics, not treated as structural ordering failures. A same-clock incoherence such as
  tm<t0 invalidates the affected metric and is never reported as latency.

Sampling:
  The default fixed set is {DEFAULT_SAMPLES} samples. A completed set below {MIN_P99_SAMPLES}
  samples is exploratory/experimental for p99; a capture that misses its requested target is
  invalid even when it happens to exceed that minimum.

Raw data:
  {raw_note}

Runtime diagnostics:
  New benchmark rows bind their complete per-launch device log and exact launch command under
  logs/. These files are collected only after the entire queue has stopped, so no log SSH or disk
  read is added during capture or between measurement points. A row reports "unavailable" rather
  than silently substituting a partial log when collection fails or the 32 MiB safety bound is
  exceeded.

Engine provenance:
  Export does not contact a measurement target. When onboarding-captured, validated TensorRT
  build metadata is present in summary.json under each row's readiness.engine_identities model
  entry. Per-run effective sidecars bind a load run to its engine path and SHA-256. Original
  byte-for-byte device .build.json files are not included.

Privacy:
  Structured address fields, IPv4 literals, and current registered aliases/addresses are
  redacted from summaries. Runtime logs and command files are intentionally exact and unredacted
  because they are diagnostic evidence; review them before sharing with another person.

Start with manifest.json, summary.csv, and runs/*/effective-sidecar.json. Canonical descriptor
and dependency-lock snapshots are under catalog/. A host-specific modern export also includes a
post-run current readiness snapshot under readiness/. When physical-source validation has been
applied, its immutable evidence document is beside that snapshot. Result-row readiness remains the
historical state captured at measurement time; the current snapshot records later promotion.
""").encode()
        checksums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                            for name, data in sorted(files.items()))
        files["SHA256SUMS"] = checksums.encode()

        if any(len(data) > MAX_BUNDLE_MEMBER_BYTES for data in files.values()):
            raise ValueError("result bundle member exceeds the 64 MiB uncompressed limit")
        if sum(len(data) for data in files.values()) > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise ValueError("result bundle exceeds the 256 MiB uncompressed limit")

        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in sorted(files.items()):
                info = zipfile.ZipInfo(f"{archive_root}/{name}", time.localtime()[:6])
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                archive.writestr(info, data)
        return output.getvalue()
