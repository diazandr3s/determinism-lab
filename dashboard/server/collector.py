"""Pulling measurements off the devices, decoding them, and keeping the live windows.

NOT the entry point -- run `python3 server.py`. This is the data layer it imports.

Connectivity: the workstation can SSH to every devkit, but devkits often cannot route back. So
the measurement app on each devkit writes a per-run metrics file (run_<ts>_host<N>.bin) plus a
.json sidecar; this module finds the newest run per host, reads its sidecar, and
`ssh <host> tail -f`s the .bin. When a newer run appears (a new app launch) it switches and
clears the live window, so runs never mix. All aggregation happens here on the workstation; the
devkit only appends to a file, from a thread already off the isolated cores.

WHAT LIVES HERE
---------------
    ssh tail workers, the run poller, the AI-stream tailer   -- getting bytes
    wire decode + windowing                                  -- making them records
    stats, clock health, host_view, snapshot                 -- making them numbers
    HOSTS / state / _lock                                    -- the singletons all that needs
    launch()                                                 -- binds those singletons for
                                                                control.launch; BENCH calls it

Serving those numbers is server.py's job; acting on a device is control.py's. The split is not
tidiness -- the three have different failure modes. A fault here loses a chart, a fault in
control leaves a camera held open, a fault in server is a blank page.

Zero dependencies (stdlib only).
"""

import json
import hashlib
import math
import os
import atexit
import contextlib
import sys
import base64
import binascii
import queue
import re
import signal
import subprocess
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from pathlib import Path

import bench
import control

# Keep direct imports and ``python server.py`` independent of the caller's working directory.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from labctl import catalog as descriptor_catalog  # noqa: E402
from labctl import metrics_wire  # noqa: E402
from labctl.errors import ValidationError  # noqa: E402
from labctl.registry import DeviceOperationLease  # noqa: E402
from labctl import host_span as host_span_wire  # noqa: E402
import host_span_ingest  # noqa: E402

WINDOW = 2000
CHART = 600
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
# Set DETERMINISM_LAB_GPU_POLL=0 to silence the 5 s host probe. For MEASURING the
# dashboard's own footprint; see AGENTS.md, "Measurement invariants".
GPU_POLL_ENABLED = os.environ.get("DETERMINISM_LAB_GPU_POLL", "1") != "0"
# Quiet capture: benchmark points measure with this host's live stream down. On by
# default; =0 restores the streamed path, for measuring what that path costs.
QUIET_CAPTURE = os.environ.get("DETERMINISM_LAB_QUIET_CAPTURE", "1") != "0"
MAX_REMOTE_SIDECAR_BYTES = 256 * 1024
MAX_REMOTE_ERROR_BYTES = 16 * 1024
CUSTOM_ARTIFACT_READ_RETRIES = 3
# Avoid making one missed bridge announcement durable until the dashboard restarts. This is much
# slower than the five-second host poll, so recovery does not turn discovery into constant load.
HSB_DISCOVERY_RETRY_BASE_S = 30.0
HSB_DISCOVERY_RETRY_MAX_S = 300.0
# The flat sidecar field predates the structured scheduling/v1 object. Keep its two released EBS
# modes readable while accepting the native identities emitted by current binaries. This is a
# closed set: an unknown value still means the controller cannot safely interpret the run.
EFFECTIVE_SCHEDULERS = frozenset({"busypoll", "simple", "event_based", "greedy"})

# ---------------------------------------------------------------------------------------------
# QUIET CAPTURE: hosts whose live stream is suspended because a benchmark point is being measured.
#
# MEASURED, not assumed. The continuous `tail -f` -- an ssh channel encrypting and forwarding every
# metrics record as the app writes it -- costs the measured machine ~0.10 ms on critical-compute
# p50 and ~0.15 ms on p99. That is larger than the 5 s host probe's effect on the same statistics,
# which was the opposite of the prediction. The active quiet-capture contract is documented in
# See AGENTS.md, "Measurement invariants".
#
# A benchmark point is exactly the run whose numbers get published, so for the duration of its
# capture window the dashboard stops streaming from that host and reads the run file afterwards
# instead. The app is already writing the whole run to disk; nothing is lost but the live chart,
# and only for that host, and only while it is measuring.
_QUIET = {}  # host_id -> benchmark|maintenance; only benchmark pauses are user-facing
_quiet_lock = threading.Lock()
_quiet_changed = threading.Condition(_quiet_lock)
_quiet_ack = defaultdict(set)
_remote_activity = defaultdict(int)


def quiet_begin(host_id, timeout=8.0, require_reader_ack=True, reason="benchmark"):
    """Suspend new remote work and wait for the requested quietness contract.

    Benchmark capture requires both long-lived metric readers to acknowledge that their SSH
    processes have stopped. A short manual maintenance operation only needs to prevent new work
    and drain any SSH command already in flight; requiring reader acknowledgements there makes a
    freshly started dashboard with no reader workers wait eight seconds and reject a safe action.
    """
    with _quiet_changed:
        _quiet_ack[host_id].clear()
        _QUIET[host_id] = reason if reason in ("benchmark", "maintenance") else "maintenance"
        _quiet_changed.notify_all()
        deadline = time.monotonic() + timeout
        required = {"critical", "ai"} if require_reader_ack else set()
        while (not required.issubset(_quiet_ack[host_id])
               or _remote_activity.get(host_id, 0) != 0):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"[host {host_id}] quiet-mode acknowledgement timed out; "
                      f"got {sorted(_quiet_ack[host_id])}", flush=True)
                return False
            _quiet_changed.wait(min(remaining, 0.25))
        return True


def quiet_end(host_id):
    with _quiet_changed:
        _QUIET.pop(host_id, None)
        _quiet_ack.pop(host_id, None)
        _quiet_changed.notify_all()


def is_quiet(host_id):
    with _quiet_lock:
        return host_id in _QUIET


def quiet_reason(host_id):
    with _quiet_lock:
        return _QUIET.get(host_id)


def _ack_quiet(host_id, component):
    with _quiet_changed:
        if host_id in _QUIET:
            _quiet_ack[host_id].add(component)
            _quiet_changed.notify_all()


def _reserve_remote_activity(host_id):
    """Atomically refuse new target probes/polls after quiet mode starts."""
    with _quiet_changed:
        if host_id in _QUIET:
            return False
        _remote_activity[host_id] += 1
        return True


def _release_remote_activity(host_id):
    with _quiet_changed:
        remaining = _remote_activity.get(host_id, 0) - 1
        if remaining > 0:
            _remote_activity[host_id] = remaining
        else:
            _remote_activity.pop(host_id, None)
        _quiet_changed.notify_all()


@contextlib.contextmanager
def _target_operation_lease(host_id, expected_device_uuid=None):
    prof = PROFILES.get(host_id)
    if prof is None:
        raise ValidationError(f"host {host_id} is no longer registered")
    if expected_device_uuid is not None and prof.device_uuid != expected_device_uuid:
        raise ValidationError(f"host {host_id} changed physical identity")
    keys = ["device-uuid:" + prof.device_uuid]
    if prof.target_fingerprint_sha256:
        keys.append("target-fingerprint:" + prof.target_fingerprint_sha256)
    with DeviceOperationLease(
            platform_profile.REGISTRY_PATH, keys,
            owner_token=_dashboard_lease_owner()):
        current = PROFILES.get(host_id)
        if current is None or current.device_uuid != prof.device_uuid:
            raise ValidationError(
                f"host {host_id} changed physical identity while waiting for its lease")
        yield current


_PIPE_EOF = object()


class PipeReader:
    """Portable non-blocking view of a subprocess pipe.

    Windows ``select`` supports sockets only, not anonymous pipes. A daemon reader thread may
    block in ``read`` safely while the owner polls this queue, handles cancellation, and kills the
    subprocess. Killing closes the pipe and lets the thread finish on every supported controller.
    """

    def __init__(self, stream, chunk_size=65536):
        self.stream = stream
        self.chunk_size = chunk_size
        self.items = queue.Queue()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            read = getattr(self.stream, "read1", self.stream.read)
            while True:
                # BufferedReader.read(n) may wait for all n bytes; metrics arrive one fixed-size
                # record at a time. read1 returns whatever the OS pipe currently has, retaining
                # streaming latency while the queue keeps cancellation portable on Windows.
                chunk = read(self.chunk_size)
                if not chunk:
                    break
                self.items.put(chunk)
        except (OSError, ValueError) as exc:
            self.items.put(exc)
        finally:
            self.items.put(_PIPE_EOF)

    def get(self, timeout=0.3):
        try:
            item = self.items.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is _PIPE_EOF:
            return b""
        if isinstance(item, Exception):
            raise item
        return item

# Every per-host fact now lives in ONE place. See platform_profile.py for what belongs there and
# what deliberately does not (anything the machine can report about itself).
#
# This file used to carry seven host-keyed dicts and index.html carried three more -- ten tables,
# in two languages, describing the same machines. Two of them had to agree ACROSS that boundary
# and nothing checked it, which is how the Mini ended up missing from the green-context table and
# K3 became a silent no-op on that host.
import platform_profile
from platform_profile import PROFILES, greenctx_split

def _dashboard_lease_owner():
    """One explicit re-entrant owner for the dashboard's coordinated worker threads."""
    return ("dashboard", os.getpid(), str(platform_profile.REGISTRY_PATH.resolve()))


class _HostAddrs(dict):
    """host_id -> (ssh alias, remote results dir), resolved LIVE from the registry.

    Live rather than a snapshot because a host can now be onboarded from the UI while the
    aggregator is running. A dict built at import time would have the new machine's controls
    fail with a KeyError until someone restarted the server.
    """

    def __getitem__(self, k):
        p = platform_profile.profiles()[k]
        return (p.alias, p.results_dir)

    def get(self, k, default=None):
        p = platform_profile.profiles().get(k)
        return (p.alias, p.results_dir) if p else default

    def __contains__(self, k):
        return k in platform_profile.profiles()

    def __iter__(self):
        return iter(platform_profile.profiles())

    def items(self):
        return {k: (p.alias, p.results_dir)
                for k, p in platform_profile.profiles().items()}.items()


HOSTS = _HostAddrs()


# Per-host TensorRT engines, keyed by MODEL. Engines are GPU-ARCHITECTURE specific, so there is
# no shared default that works -- pointing a host at another machine's engine makes the AI
# workload refuse to start. Every host carries the same two models so the antagonist can be
# compared like for like; only the architecture the engine was built for differs.
#
# Both are Apache-2.0. DA3-LARGE/GIANT are CC-BY-NC and deliberately excluded.
#
# Standalone DA3-BASE, measured on each box at build time (% of the 16.7 ms frame budget):
#   input   T7000 dGPU    Mini Thor iGPU    Spark GB10
#   294        15%          5.30 ms/32%      4.74 ms/28%
#   504        21%         10.75 ms/64%      9.02 ms/54%
#   714        36%         19.30 ms/116%    17.63 ms/106%
# The two integrated parts land within ~10% of each other, as expected. BASE is over budget on
# them at mid resolutions -- a legitimate demo state, but SMALL is what shows a contended
# pipeline that still holds, which is why both are installed everywhere.
AI_MODELS = list(descriptor_catalog.ai_model_ids())
DEFAULT_AI_MODEL = descriptor_catalog.default_ai_model_id()
DEFAULT_APPLICATION_ID = descriptor_catalog.default_application_id()
DEFAULT_APPLICATION = descriptor_catalog.application_descriptor(DEFAULT_APPLICATION_ID)

# Engine paths, HSB cabling, green-context geometry, the measured N-body SM floor and the
# nvidia-smi index all moved to platform_profile.py, where each machine is described once. The
# reasoning that used to live in these comments moved with them.

_lock = threading.Lock()
# Every `ssh ... tail -f` we spawn, so they can be reaped on exit. Without this, killing the
# aggregator orphans one ssh per host, and they keep streaming from the devkits forever -- they
# accumulate silently across restarts (four were found alive after a few restarts).
_LIVE_TAILS = set()
_tails_lock = threading.Lock()


def _track_tail(proc):
    with _tails_lock:
        _LIVE_TAILS.add(proc)
    return proc


def _stop_tail(proc):
    if proc is None:
        return
    with _tails_lock:
        _LIVE_TAILS.discard(proc)
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:
        pass


def _watch_identity(profile):
    return (profile.device_uuid, profile.alias, profile.results_dir)


def _worker_device_uuid(identity):
    return identity[0] if isinstance(identity, tuple) else identity


def _worker_state_current(host_id, identity):
    """Cheap in-process generation check immediately before a worker publishes."""
    expected = _worker_device_uuid(identity)
    with _lock:
        current = state.get(host_id)
        return bool(current and current.get("_device_uuid") == expected)


def host_removed(host_id, device_uuid=None):
    """True once this host is no longer in the registry.

    Worker threads are started per host at startup and OUTLIVE the host. Settings -> Remove
    deletes the registry entry; PROFILES resolves live, by design, so that adding a machine does
    not need a restart -- which means the very next `PROFILES[host_id]` in a worker raises
    KeyError. Supervised, that turned into a 5-second crash-restart loop printing the same
    traceback forever, for a device the operator had deliberately removed.

    A removed host is a NORMAL end of life for these threads, not a failure, so they check this
    and return rather than being killed by an exception that reads like a bug.
    """
    profile = PROFILES.get(host_id)
    if profile is None:
        return True
    if device_uuid is None:
        return False
    # Older/injected workers pass only the immutable UUID. Current workers also bind connection
    # coordinates, so editing an alias or results directory makes the old tails exit and permits a
    # fresh watcher. Device identity itself remains stable; historical results are not orphaned.
    expected = (_watch_identity(profile) if isinstance(device_uuid, tuple)
                else profile.device_uuid)
    return expected != device_uuid


def _supervised(fn, name, host_id=None, device_uuid=None):
    """Run a worker thread so that a crash is LOUD.

    run_poller died on a NameError and took the GPU readout, graphics state and run detection
    with it -- silently, because a dead daemon thread looks exactly like an idle one. Anything
    long-lived gets wrapped so the failure is visible and the thread restarts.

    `host_id` makes the wrapper aware that a worker can legitimately be obsolete: if the host is
    gone, stop, and say so once. Without it a removal is indistinguishable from a bug, and the
    restart loop makes the log unreadable for every OTHER host too.
    """
    def wrapper(*args, **kwargs):
        while True:
            if host_id is not None and host_removed(host_id, device_uuid):
                print(f"[{name}] host {host_id} removed; worker stopping", flush=True)
                return
            try:
                fn(*args, **kwargs)
                return
            except Exception:
                # Losing the race is expected: the entry can disappear between the check above and
                # a PROFILES lookup inside fn. Same outcome, so do not call it a crash.
                if host_id is not None and host_removed(host_id, device_uuid):
                    print(f"[{name}] host {host_id} removed; worker stopping", flush=True)
                    return
                import traceback
                print(f"[{name}] worker crashed; restarting in 5s:", flush=True)
                traceback.print_exc()
                time.sleep(5)
    return wrapper


def _reap_tails(*_args):
    with _tails_lock:
        tails = list(_LIVE_TAILS)
        _LIVE_TAILS.clear()
    for proc in tails:
        _stop_tail(proc)
DISCARD_SECONDS = 3.0  # discard each run's first seconds (frame-1 CUDA/TRT/Holoviz warmup,
#                        GPU clock ramp, settling). Steady-state by ~1s; 3s = margin. Tunable.
START_GRACE = 60.0  # after a start/restart request, show "starting" until data flows

state = defaultdict(
    lambda: {
        # Bound by ensure_watched. Recycled host IDs must never inherit a prior worker's state.
        "_device_uuid": None,
        # Drift anchors: the FIRST and most recent (t0, t1) pair of this run. The frequency ratio
        # between the FPGA's clock and the host's is (dt1/dt0) over the longest interval available.
        # This is useful clock-rate evidence; it cannot establish the event semantics needed to
        # turn the cross-clock t1-t0 observation into absolute latency.
        "clock_anchor": None,   # (t0, t1) of the first post-warmup record
        "clock_last": None,     # (t0, t1) of the most recent record
        "readout": deque(maxlen=WINDOW),    # tm-t0, FPGA clock only -> drift-free
        "xmit": deque(maxlen=WINDOW),       # t1-tm, crosses clocks -> NOT drift-free
        "host_path": deque(maxlen=WINDOW),  # t1-t2, full receiver-to-synchronized-result path
        "compute": deque(maxlen=WINDOW),    # tf-t2, async prep completion + critical kernel
        "transport": deque(maxlen=WINDOW),  # t1-t0 source timestamp -> host observation
        "prep": deque(maxlen=WINDOW),       # t1-tf, host dispatch through async prep enqueue
        "frame_prep_gpu": deque(maxlen=WINDOW),  # CUDA-event completed frame preparation
        "ai": deque(maxlen=WINDOW),         # topology-local accepted work; independent AI stream
        "frames": deque(maxlen=WINDOW),
        "run_id": None,
        "run_file": None,
        "config": {},
        "manifest_status": "none",
        "manifest_error": "no run sidecar has been observed",
        "activation_evidence": {"critical": "pending", "ai": "not_requested",
                                "camera_viewer": "not_requested",
                                "depth_viewer": "not_requested"},
        "invalid_records": 0,
        # Finalized custom applications use a bounded, independently verified host-span artifact
        # rather than the reference application's live MetricsRecord tail.
        "custom_spans": {},
        "custom_stats": {},
        "custom_qualification": None,
        "custom_dropped_records": 0,
        "artifact_finalized": False,
        "last_rx": 0.0,
        "run_max": 0.0,            # historical worst-case compute THIS run (post-warmup)
        "run_max_host_path": 0.0,
        "run_max_transport": 0.0,  # historical worst-case transport THIS run (post-warmup)
        "run_max_prep": 0.0,
        "run_max_ai": 0.0,
        "run_started_at": None,  # wall time of this run's first record
        "starting_requested_at": 0.0,  # wall time a start/restart was requested
        "last_launch_command": None,  # exact most recent application start/restart command
        "last_launch_log_token": None,  # controller-generated immutable per-launch log identity
        "dashboard_launch_active": False,  # accepted dashboard start not yet successfully stopped
        "last_launch_error": None,    # immediate launcher failure, if any
        "last_launch_error_at": None,
        # Retained for Logs after Stop clears the live failure status; replaced by the next start.
        "last_launch_diagnostic_error": None,
        "graphics": None,   # is the desktop (gdm) running on this host? None = unknown yet
        "graphics_observed_at": None,  # wall time of an actual host probe/control verification
        "graphics_observation_source": None,
        "reachable": None,
        "ai_inline": False,    # compatibility: did a legacy critical stream carry ai_ns?
        "ai_accepted": 0,     # accepted records in the independent AI stream this run
        "ai_admission_drops": 0,  # latest native cumulative admission-drop counter
        "last_ai_aux": None,  # previous counter snapshot; None across a run boundary
        "mps": False,          # was the last launch under CUDA MPS?
        "distributed": False,  # launch intent until a verified sidecar supplies actual topology
        "last_frame": None,  # last sensor frame index seen (for drop detection)
        "gap_count": 0,      # frames the pipeline never delivered = it could not keep up
        "gpu": {},           # {util, power, power_max} of the measurement GPU (AI duty cycle)
        "gpus": [],          # every GPU on the host: [{index, name, util, power, power_max}]
        "distributed_built": None,  # is critical_path_distributed present? None = not probed yet
        "clocks": {},        # measurement GPU's clock-lock state; {} = not probed yet
        "rt_kernel": None,
        "ai_model": None,    # which Depth Anything model the last launch used
        "application_id": DEFAULT_APPLICATION_ID,
        "runner_adapter": DEFAULT_APPLICATION["runner_adapter"],
        # Application/topology are replaced from every verified effective sidecar. The remembered
        # values exist only so a just-accepted launch can render before the first run appears.
    }
)


def activation_view(st):
    """What runtime activation is independently evidenced, never inferred from the sidecar."""
    evidence = dict(st.get("activation_evidence") or {})
    cfg = st.get("config") or {}
    if st.get("runner_adapter") == "host-span-artifact":
        finalized = (st.get("manifest_status") == "verified"
                     and st.get("artifact_finalized") is True
                     and cfg.get("manifest_complete") is True)
        return {
            "status": "ready" if finalized else "pending",
            "roles": {"measurement": "ready" if finalized else "pending"},
            "manifest_complete": cfg.get("manifest_complete") is True,
        }
    requested = {
        "critical": True,
        "ai": bool(cfg.get("load") or cfg.get("show_depth")),
        "camera_viewer": bool(cfg.get("show_camera")),
        "depth_viewer": bool(cfg.get("show_depth")),
    }
    checks = {}
    for role, wanted in requested.items():
        if not wanted:
            checks[role] = "not_requested"
        elif role in ("camera_viewer", "depth_viewer"):
            # Native has no durable viewer-ready signal. "unknown" is intentionally distinct from
            # both requested and ready; manifest_complete describes the envelope, not activation.
            checks[role] = "unknown"
        else:
            checks[role] = evidence.get(role, "pending")
    required = [checks[role] for role, wanted in requested.items() if wanted]
    if any(value == "unknown" for value in required):
        status = "unknown"
    elif required and all(value == "ready" for value in required):
        status = "ready"
    else:
        status = "pending"
    return {"status": status, "roles": checks,
            "manifest_complete": cfg.get("manifest_complete") is True}


def stats(vals):
    """Live-window summary. Percentiles come from bench.summarize so there is exactly one
    percentile implementation in this server -- the live tiles and the benchmark table must not be
    able to disagree about what p99 means."""
    s = bench.summarize(vals)
    if not s:
        return {}
    # values are milliseconds; 2 decimals keeps sub-ms differences visible on the tiles
    return {k: (round(s[k], 2) if k != "n" else s[k])
            for k in ("n", "min", "mean", "p50", "p99", "max", "std")}


def host_span_stats(vals):
    """Summary for generic host spans, retaining nanosecond-scale values after ms conversion."""
    if not vals:
        return {}
    ordered = sorted(vals)
    count = len(ordered)
    mean = sum(ordered) / count
    variance = sum((value - mean) ** 2 for value in ordered) / count
    percentile = lambda fraction: ordered[
        min(count - 1, max(0, math.ceil(fraction * count) - 1))
    ]
    return {
        "n": count,
        "min": round(ordered[0], 6),
        "mean": round(mean, 6),
        "p50": round(percentile(0.50), 6),
        "p99": round(percentile(0.99), 6),
        "max": round(ordered[-1], 6),
        "std": round(variance ** 0.5, 6),
    }


def _bounded_command(command, *, stdout_limit, timeout):
    """Run one argv while bounding untrusted stdout and retaining a bounded stderr tail."""
    if not isinstance(stdout_limit, int) or stdout_limit < 1:
        raise ValueError("stdout_limit must be positive")
    try:
        process = subprocess.Popen(
            list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    except OSError:
        raise

    streams = (process.stdout, process.stderr)
    retained = [bytearray(), bytearray()]
    overflow = [False, False]

    def drain(index, limit, keep_tail):
        stream = streams[index]
        try:
            while stream is not None:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                if keep_tail:
                    retained[index].extend(chunk)
                    excess = len(retained[index]) - limit
                    if excess > 0:
                        overflow[index] = True
                        del retained[index][:excess]
                else:
                    remaining = limit - len(retained[index])
                    if remaining > 0:
                        retained[index].extend(chunk[:remaining])
                    if len(chunk) > max(remaining, 0):
                        overflow[index] = True
        except (OSError, ValueError):
            # The main thread closes pipes after timeout or if a descendant inherited them.
            overflow[index] = True

    readers = [
        threading.Thread(target=drain, args=(0, stdout_limit, False), daemon=True),
        threading.Thread(target=drain, args=(1, MAX_REMOTE_ERROR_BYTES, True), daemon=True),
    ]
    for reader in readers:
        reader.start()

    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        for reader in readers:
            reader.join(timeout=1)
        for stream in streams:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        for reader in readers:
            reader.join(timeout=1)

    if timed_out:
        raise subprocess.TimeoutExpired(list(command), timeout)
    if any(reader.is_alive() for reader in readers):
        raise ValueError("remote command left an inherited output stream open")
    if overflow[0]:
        raise ValueError(f"remote response exceeds the {stdout_limit}-byte bound")
    return subprocess.CompletedProcess(
        list(command), process.returncode, bytes(retained[0]), bytes(retained[1]))


def collect_runtime_log(host_id, token):
    """Fetch one complete bounded per-launch log after the benchmark queue has stopped."""
    if type(host_id) is not int or not re.fullmatch(r"[0-9a-f]{32}", str(token or "")):
        return {"ok": False, "error": "invalid runtime-log request"}
    profile = platform_profile.profiles().get(host_id)
    if profile is None:
        return {"ok": False, "error": "benchmark target is no longer registered"}
    try:
        alias = control.validate_ssh_target(profile.alias)
        results_dir = control.validate_remote_path(profile.results_dir)
        guard = control.target_fingerprint_guard(profile.target_fingerprint_sha256 or "")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    path = f"{results_dir}/logs/run-{token}.log"
    command = (
        guard
        + f"log_file={path}; "
        + "[ -f \"$log_file\" ] || { echo 'runtime log is missing' >&2; exit 4; }; "
        + "[ ! -L \"$log_file\" ] || { echo 'runtime log is a symlink' >&2; exit 5; }; "
        + "bytes=$(stat -c%s \"$log_file\" 2>/dev/null) || exit 6; "
        + f"[ \"$bytes\" -le {bench.MAX_RUNTIME_LOG_BYTES} ] || "
          "{ echo 'runtime log exceeds the 32 MiB safety bound' >&2; exit 7; }; "
        + "cat \"$log_file\""
    )
    try:
        response = _bounded_command(
            control.ssh_argv(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8")
            + [command], stdout_limit=bench.MAX_RUNTIME_LOG_BYTES, timeout=120)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if response.returncode:
        error = response.stderr.decode("utf-8", errors="replace").strip()[-1000:]
        return {"ok": False, "error": error or "remote runtime-log read failed"}
    return {"ok": True, "data": response.stdout}


def _unique_json_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key {key!r}")
        value[key] = item
    return value


def _strict_json_object(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_REMOTE_SIDECAR_BYTES:
        raise ValueError("sidecar is empty or outside its byte bound")
    try:
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_json_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"sidecar is not strict UTF-8 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("sidecar is not an object")
    return value


def _remote_regular_fd_command(path, *, minimum, maximum, payload_command):
    """Open one remote path once, bind its inode/size, then consume only that descriptor."""
    quoted = f'"{path}"'
    return (
        f"[ -f {quoted} ] && [ ! -L {quoted} ] || exit 64; "
        f"exec 8<{quoted} || exit 65; "
        "fd_meta=$(LC_ALL=C stat -Lc '%F|%s|%d|%i' /proc/$$/fd/8 2>/dev/null) "
        "|| exit 66; "
        "fd_kind=${fd_meta%%|*}; fd_rest=${fd_meta#*|}; "
        "fd_size=${fd_rest%%|*}; fd_rest=${fd_rest#*|}; "
        "fd_device=${fd_rest%%|*}; fd_inode=${fd_rest#*|}; "
        "[ \"$fd_kind\" = 'regular file' ] || exit 67; "
        f"path_identity=$(LC_ALL=C stat -Lc '%d|%i' {quoted} 2>/dev/null) || exit 68; "
        f"[ ! -L {quoted} ] && [ \"$path_identity\" = \"$fd_device|$fd_inode\" ] "
        "|| exit 69; "
        "case \"$fd_size\" in ''|*[!0-9]*) exit 70;; esac; "
        f"[ \"$fd_size\" -ge {minimum} ] && [ \"$fd_size\" -le {maximum} ] "
        "|| exit 71; "
        + payload_command
    )


def latest_run(alias, rdir, host_id, target_fingerprint_sha256=""):
    """Return the newest reference ``.bin`` or finalized custom ``.hspan`` run."""
    try:
        guard = control.target_fingerprint_guard(target_fingerprint_sha256)
        response = subprocess.run(
            control.ssh_argv(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6")
            + [guard + (
                f"for candidate in $(ls -t {rdir}/run_*_host{host_id}.bin "
                f"{rdir}/run_*_host{host_id}.hspan 2>/dev/null); do "
                "sidecar=${candidate%.*}.json; "
                "if [ -f \"$sidecar\" ] && [ ! -L \"$sidecar\" ]; then "
                "printf '%s\\n' \"$candidate\"; break; fi; done"
            )],
            capture_output=True, text=True, timeout=12,
        )
        out = response.stdout.strip() if response.returncode == 0 else ""
    except (subprocess.SubprocessError, OSError, ValueError):
        return None, {}
    if not out:
        return None, {}
    # A path returned by `ls` is still remote input. Refuse whitespace/shell punctuation before it
    # is interpolated into the following `cat`/`tail` command.
    expected_suffixes = (f"_host{host_id}.bin", f"_host{host_id}.hspan")
    if ("\n" in out or not re.fullmatch(r"[A-Za-z0-9_./~+\-]+", out)
            or not out.endswith(expected_suffixes)):
        return None, {"_manifest_error": "newest run path is unsafe or malformed"}
    cfg = {}
    try:
        sidecar = out.rsplit('.', 1)[0] + ".json"
        command = _remote_regular_fd_command(
            sidecar, minimum=1, maximum=MAX_REMOTE_SIDECAR_BYTES,
            payload_command="cat <&8",
        )
        response = _bounded_command(
            control.ssh_argv(alias, "-o", "BatchMode=yes") + [guard + command],
            stdout_limit=MAX_REMOTE_SIDECAR_BYTES,
            timeout=12,
        )
        if response.returncode:
            reason = response.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(reason[-1000:] or "remote sidecar read failed")
        cfg = _strict_json_object(response.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        cfg = {"_manifest_error": f"sidecar missing or invalid: {exc}"}
    return out, cfg


def sidecar_ready_for_announce(cfg):
    """Return false while target-side runtime attestation is still being finalized.

    The application publishes its immutable run identity before the launcher inspects live
    scheduler threads.  The attestation helper then atomically replaces that same JSON path with
    ``verified``, ``diagnostic`` or ``mismatch`` evidence.  Announcing the temporary ``pending``
    document is a race: the run poller keys generations by metrics filename, so it would otherwise
    remember the path and never announce the finalized bytes written under that same name.

    Delaying the announcement also makes the dashboard's definition of "live" honest: a requested
    scheduling configuration is not ready for display or measurement until its target-side
    observation has reached a terminal state.
    """
    return not (
        isinstance(cfg, dict)
        and isinstance(cfg.get("scheduling_requested"), dict)
        and cfg.get("runtime_attestation_status") == "pending"
    )


def read_host_span_artifact(
    alias, path, *, max_records=host_span_ingest.MAX_DASHBOARD_RECORDS,
    target_fingerprint_sha256="",
):
    """Read one bounded finalized artifact from its immutable registered target.

    The remote command emits a closed envelope only after checking the byte size.  Local parsing
    checks the envelope, declared size, base64, and exact byte length before the artifact verifier
    is allowed to inspect the header or records.
    """
    try:
        alias = control.validate_ssh_target(alias)
        guard = control.target_fingerprint_guard(target_fingerprint_sha256)
        limit = int(max_records)
    except (TypeError, ValueError) as exc:
        raise host_span_ingest.HostSpanIngestError(str(exc)) from exc
    if not 1 <= limit <= host_span_ingest.MAX_DASHBOARD_RECORDS:
        raise host_span_ingest.HostSpanIngestError("host-span remote read limit is invalid")
    if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./~+\-]+", path)
            or not path.endswith(".hspan")):
        raise host_span_ingest.HostSpanIngestError("host-span run path is missing or unsafe")
    minimum = host_span_wire.HEADER_SIZE
    maximum = minimum + limit * host_span_wire.RECORD_SIZE
    command = _remote_regular_fd_command(
        path, minimum=minimum, maximum=maximum,
        payload_command=(
            "printf 'DLSIZE:%s\\nDLDATA:' \"$fd_size\"; "
            "base64 -w0 <&8; printf '\\nDLEND\\n'"
        ),
    )
    encoded_limit = 4 * ((maximum + 2) // 3)
    envelope_limit = encoded_limit + 96
    try:
        response = _bounded_command(
            control.ssh_argv(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8")
            + [guard + command],
            stdout_limit=envelope_limit,
            timeout=45,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise host_span_ingest.HostSpanIngestError(f"SSH host-span read failed: {exc}") from exc
    except ValueError as exc:
        raise host_span_ingest.HostSpanIngestError(str(exc)) from exc
    if response.returncode:
        reason = response.stderr.decode("utf-8", errors="replace").strip()
        raise host_span_ingest.HostSpanIngestError(
            reason[-1000:] or "remote artifact is missing or outside its size bound")
    match = re.fullmatch(
        rb"DLSIZE:([0-9]+)\nDLDATA:([A-Za-z0-9+/=]*)\nDLEND\n?",
        response.stdout or b"",
    )
    if not match:
        raise host_span_ingest.HostSpanIngestError("remote host-span response was truncated")
    declared = int(match.group(1))
    if not minimum <= declared <= maximum:
        raise host_span_ingest.HostSpanIngestError("remote host-span size is outside its bound")
    try:
        artifact = base64.b64decode(match.group(2), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise host_span_ingest.HostSpanIngestError(
            f"remote host-span base64 is invalid: {exc}"
        ) from exc
    if len(artifact) != declared:
        raise host_span_ingest.HostSpanIngestError(
            "remote host-span declared size does not match transferred bytes"
        )
    return artifact


def apply_host_span_run_state(st, ingested, newest):
    """Replace one host's live reference state with a verified finite custom run."""
    manifest = ingested["manifest"]
    for field in ("compute", "host_path", "transport", "prep", "frame_prep_gpu", "ai",
                  "readout", "xmit", "frames"):
        st[field].clear()
    st["custom_spans"] = {
        field: list(values)[-CHART:]
        for field, values in ingested["custom_spans"].items()
    }
    st["custom_stats"] = {
        field: host_span_stats(values)
        for field, values in ingested["custom_spans"].items()
    }
    st["custom_qualification"] = dict(ingested["qualification"])
    st["custom_dropped_records"] = ingested["dropped_records"]
    st["artifact_finalized"] = True
    st["frames"].extend(ingested["sample_ids"][-CHART:])
    st["run_id"] = manifest["run_id"]
    st["run_file"] = newest
    st["config"] = manifest
    st["manifest_status"] = "verified"
    st["manifest_error"] = ""
    st["activation_evidence"] = {"measurement": "ready"}
    st["application_id"] = manifest["application_id"]
    st["runner_adapter"] = ingested["application"]["runner_adapter"]
    st["distributed"] = False
    st["invalid_records"] = ingested["invalid_records"]
    st["last_rx"] = 0.0
    st["run_started_at"] = None
    st["last_frame"] = None
    st["gap_count"] = 0
    st["clock_anchor"] = None
    st["clock_last"] = None


def _mark_host_span_run_invalid(host_id, expected_device_uuid, newest, error):
    """Publish an explicit observe-only failure without trusting identity from a bad sidecar."""
    with _lock:
        st = state[host_id]
        if st.get("_device_uuid") != expected_device_uuid:
            return False
        for field in ("compute", "host_path", "transport", "prep", "frame_prep_gpu", "ai",
                      "readout", "xmit", "frames"):
            st[field].clear()
        st["custom_spans"] = {}
        st["custom_stats"] = {}
        st["custom_qualification"] = None
        st["custom_dropped_records"] = 0
        st["artifact_finalized"] = False
        st["run_id"] = Path(newest).stem
        st["run_file"] = newest
        st["config"] = {}
        st["manifest_status"] = "invalid"
        st["manifest_error"] = str(error)
        st["invalid_records"] = 0
        st["application_id"] = ""
        st["runner_adapter"] = "host-span-artifact"
        st["distributed"] = False
        st["activation_evidence"] = {"measurement": "invalid"}
    return True


def validate_sidecar(cfg, host_id, path):
    """Return ``(status, error, normalized)`` for a run sidecar.

    Explicit v3 legacy sidecars remain viewable but are not benchmark-verifiable. Schema-v1
    sidecars carry effective configuration and a UUID and are the only `verified` form.
    """
    if not isinstance(cfg, dict) or cfg.get("_manifest_error"):
        return "invalid", str((cfg or {}).get("_manifest_error") or "sidecar missing"), {}
    if type(host_id) is not int or not 1 <= host_id <= 255:
        return "invalid", f"collector host_id {host_id!r} is outside wire range 1..255", dict(cfg)
    if cfg.get("wire_version") != metrics_wire.VERSION:
        return ("invalid",
                f"wire version {cfg.get('wire_version')!r}, expected {metrics_wire.VERSION}",
                dict(cfg))
    if type(cfg.get("host_id")) is not int or not 1 <= cfg["host_id"] <= 255:
        return "invalid", "sidecar host_id must be an integer in wire range 1..255", dict(cfg)
    if cfg.get("host_id") != host_id:
        return "invalid", f"sidecar host_id {cfg.get('host_id')!r} does not match {host_id}", dict(cfg)
    expected_run = Path(path).stem
    if cfg.get("run_id") != expected_run:
        return "invalid", "sidecar run_id does not match the metrics filename", dict(cfg)
    if cfg.get("schema_version") is None:
        return "legacy", "legacy sidecar has no effective-configuration schema", dict(cfg)
    if cfg.get("schema_version") != 1:
        return "invalid", f"unsupported sidecar schema {cfg.get('schema_version')!r}", dict(cfg)
    if cfg.get("manifest_complete") is not True:
        return "invalid", "sidecar was published before effective configuration was complete", dict(cfg)
    try:
        run_uuid = uuid.UUID(str(cfg.get("run_uuid")))
    except (ValueError, TypeError, AttributeError):
        return "invalid", "sidecar run_uuid is missing or invalid", dict(cfg)
    if run_uuid.version != 4:
        return "invalid", "sidecar run_uuid must be UUIDv4", dict(cfg)
    try:
        device_uuid = str(uuid.UUID(str(cfg.get("device_uuid"))))
    except (ValueError, TypeError, AttributeError):
        return "invalid", "sidecar device_uuid is missing or invalid", dict(cfg)
    profile = PROFILES.get(host_id)
    if profile and device_uuid != profile.device_uuid:
        return "invalid", "sidecar belongs to a different immutable device identity", dict(cfg)
    normalized = dict(cfg)
    image_digest = cfg.get("image_digest") or cfg.get("image_id")
    if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", str(image_digest or "")):
        return "invalid", "sidecar image digest is missing or not an immutable sha256 ID", normalized
    if (cfg.get("image_digest") and cfg.get("image_id")
            and cfg["image_digest"] != cfg["image_id"]):
        return "invalid", "sidecar image_id and image_digest disagree", normalized
    normalized["image_digest"] = image_digest
    normalized.setdefault("image_id", image_digest)
    # Effective configuration can still drive the live display when it predates the full
    # comparison-grade provenance contract. Keep those runs visible as legacy/unverified; only
    # structurally unsafe sidecars are invalid/skipped.
    provenance_issues = []
    if not re.fullmatch(r"[0-9a-fA-F]{40}", str(cfg.get("git_revision") or "")):
        provenance_issues.append("git_revision is not a 40-hex commit")
    for key in ("gpu_uuid", "gpu_name", "kernel_release"):
        value = cfg.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            provenance_issues.append(f"{key} is missing or malformed")
    for key in ("binary_sha256", "deployment_manifest_sha256"):
        if not re.fullmatch(r"[0-9a-fA-F]{64}", str(cfg.get(key) or "")):
            provenance_issues.append(f"{key} is missing or malformed")
    if not isinstance(cfg.get("git_dirty"), bool):
        provenance_issues.append("git_dirty is missing or not boolean")
    if not isinstance(cfg.get("cuda_driver_version"), int) or cfg["cuda_driver_version"] <= 0:
        provenance_issues.append("cuda_driver_version is missing or invalid")
    if cfg.get("load") and (not cfg.get("engine_path") or not re.fullmatch(
            r"[0-9a-fA-F]{64}", str(cfg.get("engine_sha256") or ""))):
        provenance_issues.append("AI run is missing its engine path or sha256")
    required = ("application_id", "topology", "effective_source", "transport", "fps", "deadline_ms",
                "knobs_effective", "load", "show_camera", "show_depth")
    missing = [key for key in required if cfg.get(key) is None]
    if missing:
        return ("legacy", "sidecar missing effective fields: " + ", ".join(missing), normalized)
    if cfg.get("topology") not in ("single", "distributed"):
        return "invalid", "invalid effective topology", normalized
    try:
        expected_topology = descriptor_catalog.sidecar_topology(cfg.get("application_id"))
    except ValueError as exc:
        return "invalid", str(exc), normalized
    if cfg.get("topology") != expected_topology:
        return "invalid", "application_id conflicts with its catalog topology", normalized
    if cfg.get("effective_source") not in ("hsb", "v4l2", "sim"):
        return "invalid", "invalid effective source", normalized
    if cfg.get("transport") not in ("roce", "sockets", "coe", "v4l2", "sim"):
        return "invalid", "invalid effective transport", normalized
    source_transports = {
        "hsb": {"roce", "sockets", "coe"}, "v4l2": {"v4l2"}, "sim": {"sim"},
    }
    if cfg["transport"] not in source_transports[cfg["effective_source"]]:
        return "invalid", "effective source and transport conflict", normalized
    if any(not isinstance(cfg.get(key), bool) for key in ("load", "show_camera", "show_depth")):
        return "invalid", "effective load/viewer fields must be booleans", normalized
    if not isinstance(cfg.get("knobs_effective"), int) or cfg["knobs_effective"] < 0:
        return "invalid", "effective knobs must be a non-negative integer bitmask", normalized
    known_knobs = sum(metrics_wire.KNOB_BITS.values())
    if cfg["knobs_effective"] & ~known_knobs or cfg["knobs_effective"] & metrics_wire.KNOB_BITS["k4"]:
        return "invalid", "effective knobs contain unsupported bits", normalized
    if bool(cfg["knobs_effective"] & metrics_wire.KNOB_BITS["load"]) != cfg["load"]:
        return "invalid", "effective load flag and knob bit conflict", normalized
    if "ai_model" not in cfg:
        provenance_issues.append("ai_model is missing")
    elif cfg["load"] and cfg["ai_model"] not in AI_MODELS:
        return "invalid", "AI load sidecar has an unknown or empty ai_model", normalized
    elif not cfg["load"] and cfg["ai_model"] != "":
        return "invalid", "no-load sidecar must carry an empty ai_model", normalized

    complete_fields = (
        "start_unix_s", "start_unix_ns", "source", "gpu_target", "knobs", "camera_mode",
        "frame_limit", "kernel", "bodies", "ai_input_size", "distributed",
        "requested_source", "sim_transport", "width", "height", "sim_chunk",
        "video_format",
        "cuda_mps_requested", "cuda_mps_active", "critical_sms", "load_sms",
        "pattern_enabled", "pattern", "exposure", "analog_gain", "digital_gain",
        "dynamic_input_dims", "result_sync", "scheduler", "workers", "knobs_requested",
        "timestamp_contract", "t0_clock", "t0_semantics", "tm_clock", "tm_semantics",
        "t1_clock", "t1_semantics", "host_duration_clock", "tf_t2_encoding",
        "ai_duration_clock",
    )
    absent = [key for key in complete_fields if cfg.get(key) is None]
    if absent:
        provenance_issues.append("effective fields missing: " + ", ".join(absent))
    timestamp_fields = (
        "timestamp_contract", "t0_clock", "t0_semantics", "tm_clock", "tm_semantics",
        "t1_clock", "t1_semantics", "host_duration_clock", "tf_t2_encoding",
        "ai_duration_clock",
    )
    if not any(cfg.get(key) is None for key in timestamp_fields):
        common_timestamp_contract = {
            "timestamp_contract": "determinism-lab/timestamps/v1",
            "t1_clock": "host_realtime",
            "t1_semantics": "post_receiver_observation",
            "host_duration_clock": "host_monotonic",
            "tf_t2_encoding": "t1_plus_monotonic_delta",
            "ai_duration_clock": "host_monotonic",
        }
        source_timestamp_contract = {
            "hsb": {
                "t0_clock": "fpga_ptp", "t0_semantics": "hsb_frame_timestamp",
                "tm_clock": "fpga_ptp", "tm_semantics": "hsb_payload_timestamp",
            },
            "sim": {
                "t0_clock": "host_realtime_projected",
                "t0_semantics": "scheduled_frame_time",
                "tm_clock": "host_realtime_projected",
                "tm_semantics": "producer_payload_complete",
            },
            "v4l2": {
                "t0_clock": "absent", "t0_semantics": "absent",
                "tm_clock": "absent", "tm_semantics": "absent",
            },
        }
        expected_timestamp_contract = {
            **common_timestamp_contract,
            **source_timestamp_contract[cfg["effective_source"]],
        }
        conflicts = [
            f"{key}={cfg.get(key)!r} (expected {expected!r})"
            for key, expected in expected_timestamp_contract.items()
            if cfg.get(key) != expected
        ]
        if conflicts:
            return ("invalid", "timestamp contract conflicts with effective source: "
                    + "; ".join(conflicts), normalized)
    if cfg.get("distributed") is not None and (
            not isinstance(cfg["distributed"], bool)
            or cfg["distributed"] != (cfg["topology"] == "distributed")):
        return "invalid", "distributed flag conflicts with effective topology", normalized
    if cfg.get("requested_source") is not None and cfg["requested_source"] not in (
            "roce", "v4l2", "sim"):
        return "invalid", "invalid requested source", normalized
    if cfg.get("source") is not None:
        source_code = cfg["source"]
        if type(source_code) is not int or source_code not in metrics_wire.SOURCE_NAMES:
            return "invalid", "invalid wire source code", normalized
        observed = metrics_wire.SOURCE_NAMES[source_code]
        expected_observed = {
            ("hsb", "sockets"): "linux", ("hsb", "coe"): "coe",
            ("hsb", "roce"): "roce", ("v4l2", "v4l2"): "usb",
            ("sim", "sim"): "sim",
        }.get((cfg["effective_source"], cfg["transport"]))
        if observed != expected_observed:
            return "invalid", "wire source conflicts with effective transport", normalized
    if cfg.get("gpu_target") is not None and (
            type(cfg["gpu_target"]) is not int or cfg["gpu_target"] not in (1, 2)):
        return "invalid", "invalid GPU target", normalized
    if not any(cfg.get(key) is None for key in (
            "cuda_mps_requested", "cuda_mps_active", "critical_sms", "load_sms",
            "video_format")):
        if (type(cfg["cuda_mps_requested"]) is not bool
                or type(cfg["cuda_mps_active"]) is not bool
                or cfg["cuda_mps_requested"] != cfg["cuda_mps_active"]):
            return "invalid", "CUDA MPS requested/active sidecar evidence is inconsistent", normalized
        if type(cfg["critical_sms"]) is not int or type(cfg["load_sms"]) is not int:
            return "invalid", "effective Green Context SM allocations must be integers", normalized
        k3_active = bool(cfg["knobs_effective"] & metrics_wire.KNOB_BITS["k3"])
        if k3_active and (cfg["critical_sms"] <= 0 or cfg["load_sms"] <= 0):
            return "invalid", "active K3 sidecar has no positive SM split", normalized
        if not k3_active and (cfg["critical_sms"] != 0 or cfg["load_sms"] != 0):
            return "invalid", "inactive K3 sidecar carries a non-zero SM split", normalized
        if type(cfg["video_format"]) is not str:
            return "invalid", "effective video format must be a string", normalized
        if cfg["effective_source"] == "v4l2":
            if not re.fullmatch(r"[A-Za-z0-9]{1,4}", cfg["video_format"]):
                return "invalid", "V4L2 sidecar has an invalid effective FOURCC", normalized
            endpoint_fingerprint = cfg.get("v4l2_endpoint_fingerprint_sha256")
            if endpoint_fingerprint is None:
                # The sidecar schema remains additive v1. Historical V4L2 artifacts without this
                # newer binding stay viewable as legacy/unverified rather than becoming corrupt.
                provenance_issues.append("V4L2 endpoint fingerprint is missing")
            elif not re.fullmatch(r"[0-9a-f]{64}", str(endpoint_fingerprint)):
                return "invalid", "V4L2 sidecar has no valid endpoint fingerprint", normalized
        elif cfg["video_format"]:
            return "invalid", "non-V4L2 sidecar carries a video format", normalized
        elif cfg.get("v4l2_endpoint_fingerprint_sha256"):
            return "invalid", "non-V4L2 sidecar carries an endpoint fingerprint", normalized
    for key in ("start_unix_s", "start_unix_ns", "width", "height", "workers", "bodies"):
        if cfg.get(key) is not None and (type(cfg[key]) is not int or cfg[key] <= 0):
            return "invalid", f"effective {key} must be a positive integer", normalized
    if cfg.get("ai_input_size") is not None and (
            type(cfg["ai_input_size"]) is not int or not 294 <= cfg["ai_input_size"] <= 1400
            or cfg["ai_input_size"] % 14):
        return "invalid", "effective ai_input_size must be a multiple of 14 in 294..1400", normalized
    for key in ("frame_limit", "sim_chunk", "pattern"):
        if cfg.get(key) is not None and (type(cfg[key]) is not int or cfg[key] < 0):
            return "invalid", f"effective {key} must be a non-negative integer", normalized
    if cfg.get("camera_mode") is not None and (
            type(cfg["camera_mode"]) is not int or not 0 <= cfg["camera_mode"] <= 2):
        return "invalid", "effective camera_mode must be an integer in 0..2", normalized
    if cfg.get("pattern") is not None and cfg["pattern"] > 255:
        return "invalid", "effective pattern must fit the 0..255 sensor field", normalized
    exposure = cfg.get("exposure")
    if exposure is not None and (
            type(exposure) is not int or (exposure != -1 and not 12 <= exposure <= 65535)):
        return "invalid", "effective exposure must be -1 or 12..65535", normalized
    analog_gain = cfg.get("analog_gain")
    if analog_gain is not None and (
            type(analog_gain) is not int or not -1 <= analog_gain <= 65535):
        return "invalid", "effective analog_gain must be -1..65535", normalized
    digital_gain = cfg.get("digital_gain")
    if digital_gain is not None and (
            type(digital_gain) is not int
            or digital_gain not in {-1, 0, 1, 2, 4, 8, 16, 32, 64}):
        return "invalid", "effective digital_gain is not supported by the sensor", normalized
    if cfg.get("kernel") is not None and cfg["kernel"] not in ("off", "roi", "nbody"):
        return "invalid", "effective kernel is unknown", normalized
    if cfg.get("scheduler") is not None and cfg["scheduler"] not in EFFECTIVE_SCHEDULERS:
        return "invalid", "effective scheduler is unknown", normalized
    if cfg.get("knobs") is not None and (
            type(cfg["knobs"]) is not int or cfg["knobs"] < 0):
        return "invalid", "effective knobs must be a non-negative integer bitmask", normalized
    if cfg.get("knobs_requested") is not None and not isinstance(cfg["knobs_requested"], str):
        return "invalid", "effective knobs_requested must be a string", normalized
    if cfg.get("sim_transport") is not None:
        if cfg["effective_source"] == "sim" and cfg["sim_transport"] not in (
                "memory", "pcie", "udp", "tcp"):
            return "invalid", "invalid synthetic transport", normalized
        if cfg["effective_source"] != "sim" and cfg["sim_transport"] not in ("", None):
            return "invalid", "non-synthetic source carries a synthetic transport", normalized
    for key in ("pattern_enabled", "dynamic_input_dims", "result_sync"):
        if cfg.get(key) is not None and not isinstance(cfg[key], bool):
            return "invalid", f"effective {key} must be boolean", normalized
    # result_sync=false is structurally valid evidence for the intentional no-sync diagnostic
    # mode. Scientific qualification rejects that entire row; provenance validation must retain
    # the truthful value rather than rewriting the run or pretending its synchronized contract ran.
    if not isinstance(cfg.get("ptp_locked"), bool):
        provenance_issues.append("ptp_locked is missing or not boolean")
    if not isinstance(cfg.get("ptp_warm_start"), bool):
        provenance_issues.append("ptp_warm_start is missing or not boolean")
    if type(cfg.get("ptp_offset_ns")) is not int:  # bool is an int subclass, but not an offset
        provenance_issues.append("ptp_offset_ns is missing or not an integer")
    elif cfg.get("effective_source") != "hsb" and (
          cfg.get("ptp_locked") is not False or cfg.get("ptp_warm_start") is not False
          or cfg["ptp_offset_ns"] != 0):
        provenance_issues.append("non-HSB source carries inconsistent PTP provenance")
    if (isinstance(cfg["fps"], bool) or isinstance(cfg["deadline_ms"], bool)
            or not isinstance(cfg["fps"], (int, float))
            or not isinstance(cfg["deadline_ms"], (int, float))):
        return "invalid", "effective fps/deadline must be finite positive numbers", normalized
    fps, deadline_ms = float(cfg["fps"]), float(cfg["deadline_ms"])
    if not math.isfinite(fps) or not math.isfinite(deadline_ms) or fps <= 0 or deadline_ms <= 0:
        return "invalid", "effective fps/deadline must be finite positive numbers", normalized
    expected_deadline = 1000.0 / fps
    if not math.isclose(deadline_ms, expected_deadline, rel_tol=1e-6, abs_tol=1e-6):
        return "invalid", "effective deadline_ms does not equal 1000/fps", normalized
    if provenance_issues:
        return ("legacy", "sidecar provenance is not comparison-grade: "
                + "; ".join(provenance_issues), normalized)
    return "verified", "", normalized


def ai_tail_worker(host_id, alias, rdir, device_uuid=None):
    """Stream the AI branch's own metrics file, the same way the critical stream is read.

    The AI branch publishes an independent file in both topologies. Keeping its samples out of the
    critical stream avoids attaching an unkeyed "latest AI duration" to unrelated critical frames
    when the soft-real-time branch falls behind. This used to be polled from run_poller, which
    sleeps 5 s and already makes two other ssh round-trips per iteration; streaming keeps the AI
    chart current without changing the measured critical path.

    `tail -F` (not -f) so the tail survives the file being cleared and recreated at the start of
    each run -- with -f it would keep following the old, unlinked inode and go silent forever.

    `-s 0.05` is what keeps this chart moving at the same rate as the others, and it is NOT
    cosmetic. GNU tail normally follows via inotify and wakes on every append, but when the file
    does not exist at the moment tail starts, -F falls back to POLLING at --sleep-interval and
    stays there even after the file appears. That is the normal case here: this worker starts
    with the aggregator, long before any run has created ai_host<N>.bin. The default interval is
    1 s, so the AI samples arrived in one burst of ~60 per second while the critical stream --
    which is `tail -f` on a file latest_run has already found, so it always gets inotify --
    arrived smoothly. Same data either way, but the chart advanced in visible 1 Hz steps while
    every other chart moved at the SSE rate. Measured at the tail's own file offset:
    default -> `0 0 0 0 53 0 0 0 0 ...`, with -s 0.05 -> `6 5 5 6 5 5 ...`.
    Harmless when inotify is in use, because then the interval is never consulted.
    """
    path = f"{rdir}/ai_host{host_id}.bin"
    expected_device_uuid = _worker_device_uuid(device_uuid)
    rec = metrics_wire.RECORD_SIZE
    proc = reader = None
    buf = b""
    while True:
        if host_removed(host_id, device_uuid):
            _stop_tail(proc)
            return
        with _lock:
            observe_only = (
                (state.get(host_id) or {}).get("runner_adapter") == "host-span-artifact"
            )
        if observe_only:
            # A finalized custom artifact has no reference AI role. Tear down any older -F tail so
            # a later append to ai_hostN.bin cannot leak stale reference samples into custom state.
            _stop_tail(proc)
            proc = reader = None
            buf = b""
            time.sleep(0.25)
            continue
        if is_quiet(host_id):
            _stop_tail(proc)
            proc = reader = None
            buf = b""
            _ack_quiet(host_id, "ai")
            time.sleep(0.1)
            continue
        if proc is None:
            try:
                prof = PROFILES.get(host_id)
                guard = control.target_fingerprint_guard(
                    prof.target_fingerprint_sha256 if prof else "")
                proc = _track_tail(subprocess.Popen(
                    control.ssh_argv(
                        alias, "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5")
                    + [guard + # {path} is deliberately UNQUOTED: rdir starts with '~', which only the
                       # remote shell can expand.
                       f"tail -F -s 0.05 -c +1 {path} 2>/dev/null"],
                    stdout=subprocess.PIPE))
                reader = PipeReader(proc.stdout)
            except (OSError, subprocess.SubprocessError, ValueError):
                _stop_tail(proc)
                proc = reader = None
                time.sleep(2)
                continue
        try:
            chunk = reader.get(0.25)
        except (OSError, ValueError):
            chunk = b""
        if chunk is None:
            continue
        if chunk == b"":
            _stop_tail(proc)
            proc = reader = None
            time.sleep(2)
            continue
        buf += chunk
        n = len(buf) // rec
        if not n:
            continue
        if not _worker_state_current(host_id, device_uuid):
            _stop_tail(proc)
            return
        readiness_details = None
        with _lock:
            st = state[host_id]
            # The generation check must be in the same critical section as publication.  A
            # remove/re-add can otherwise replace state after the check above and before this
            # lock, allowing an old tail to publish into the replacement device's dashboard row.
            if st.get("_device_uuid") != expected_device_uuid:
                _stop_tail(proc)
                return
            if not st.get("ai_inline"):
                started = st["run_started_at"]
                cap = BENCH.capture_for(host_id, st["run_id"])
                if cap is not None and (started is None
                                        or (time.time() - started) < bench.SETTLE_SECONDS):
                    cap = None
                for i in range(n):
                    raw = metrics_wire.RECORD.unpack_from(buf, i * rec)
                    try:
                        raw = metrics_wire.validate_ai_record_tuple(raw)
                    except ValueError:
                        st["invalid_records"] += 1
                        continue
                    ai_ns = raw[5]
                    if ai_ns > 0:
                        cumulative_drops = int(raw[6])
                        previous_drops = st.get("last_ai_aux")
                        if previous_drops is not None and cumulative_drops < previous_drops:
                            st["invalid_records"] += 1
                            continue
                        st["last_ai_aux"] = cumulative_drops
                        st["ai_admission_drops"] = cumulative_drops
                        st["ai_accepted"] = int(st.get("ai_accepted") or 0) + 1
                        a = ai_ns / 1e6
                        st["ai"].append(a)
                        if st["activation_evidence"].get("ai") != "ready":
                            st["activation_evidence"]["ai"] = "ready"
                            readiness_details = {
                                "run_id": st.get("run_id"),
                                "manifest_status": st.get("manifest_status"),
                                "activation": activation_view(st),
                            }
                        if cap is not None:
                            # On the streamed compatibility path the first record is the clean
                            # evidence boundary.  Quiet capture (the release/default path) uses a
                            # remote role-file size snapshot and an exact prefix baseline instead.
                            cap.add_ai(a, cumulative_drops=cumulative_drops,
                                       baseline_drops=(previous_drops
                                                       if previous_drops is not None
                                                       else cumulative_drops),
                                       admission_window="previous-accepted-sample")
                        if a > st["run_max_ai"]:
                            st["run_max_ai"] = a
        buf = buf[n * rec:]
        if readiness_details:
            platform_profile.mark_application_data_ready(
                host_id, readiness_details, expected_device_uuid=expected_device_uuid)


_bridge_inflight = set()


def detect_bridge(host_id, alias, persist=True):
    """Ask the bridge who it is, record it, and (optionally) reconcile the registry.

    Runs on its own thread: enumeration waits for a broadcast inside a container, so it takes
    ~10 s, and the 5 s poll loop must not stall behind it.

    `persist` is the ONLY difference between the automatic and hand-pressed paths. Automatic
    detection has no human to confirm anything, so it writes. Detect inside the config panel fills
    the form and leaves the commit to Save -- otherwise the button would enable a Save with nothing
    left to do. The probing and the write RULES each still exist once; only the composition
    differs.
    """
    prof = PROFILES.get(host_id)
    if prof is None:
        return
    expected_device_uuid = prof.device_uuid
    # ``alias`` is retained for source compatibility with injected adapters, but connection
    # coordinates are re-resolved under the immutable-device lease below.  A saved alias is not
    # an identity and may have changed while a manual probe was waiting for another operation.
    _ = alias
    stored = (prof.hsb_ip if prof else "") or ""
    with _lock:
        marker = state[host_id].get("_device_uuid")
        if marker not in (None, expected_device_uuid):
            return
        previous_failures = int(
            ((state[host_id].get("bridge") or {}).get("failures") or 0)
        )
        state[host_id]["_device_uuid"] = expected_device_uuid
        state[host_id]["bridge"] = {"status": "detecting"}
    rc, f = 1, {}
    found = ""
    moved = False
    try:
        with _target_operation_lease(host_id, expected_device_uuid):
            current = PROFILES.get(host_id)
            if current is None or current.device_uuid != expected_device_uuid:
                return
            stored = current.hsb_ip or ""
            image_id = str((((current.readiness or {}).get("image_identity") or {})
                            .get("image_id") or ""))
            rc, f = control.ssh_probe_bridge(
                current.alias, stored, image_id, current.target_fingerprint_sha256,
                (current.readiness or {}).get("image_identity"))
            found = f.get("bridge_ip") or ""
            moved = bool(found) and bool(stored) and found != stored

            if found and persist:
                def persist_bridge(entries):
                    for e in entries:
                        if e.device_uuid != expected_device_uuid:
                            continue
                        if e.hsb_ip != found:
                            # The ADDRESS is authoritative: the bridge said it about itself, so
                            # nothing a human typed can be more correct.
                            e.hsb_ip = found
                            platform_profile.invalidate_source_readiness(
                                e,
                                "detected bridge address changed; probe and smoke the physical "
                                "source",
                                source="hsb",
                            )
                        sn = f.get("sensor_number")
                        # The CAMERA is not. It is offered as a detected default when nothing is
                        # set, and corrected when the cable has demonstrably moved -- but a value
                        # someone chose by hand on a working bench is left alone.
                        if isinstance(sn, int) and (e.expander is None or moved):
                            if e.expander != sn:
                                e.expander = sn
                                platform_profile.invalidate_source_readiness(
                                    e,
                                    "detected bridge camera changed; probe the physical source "
                                    "again",
                                    source="hsb",
                                )
                        return

                # Keep reconciliation in the same immutable-device lease as the probe. Otherwise
                # a settings save can commit newer coordinates in the gap and this stale probe can
                # overwrite them after the lease has already been released.
                platform_profile.mutate_registry(persist_bridge)
    except ValidationError as exc:
        rc, f = 1, {"error": str(exc)}
        found = ""
        moved = False

    if host_removed(host_id, expected_device_uuid):
        return
    with _lock:
        if state[host_id].get("_device_uuid") != expected_device_uuid:
            return
        state[host_id]["bridge"] = {
            "status": "ok" if found else "failed",
            "ip": found, "mac": f.get("bridge_mac"),
            "serial": f.get("serial_number"), "board": f.get("board_description"),
            "sensor_number": f.get("sensor_number"),
            "serving": f.get("serving"), "rate": f.get("delay_req_rate"),
            "iface": f.get("iface"), "ptp4l": f.get("ptp4l"),
            "moved": moved, "previous_ip": stored,
            "failures": 0 if found else previous_failures + 1,
            "at": time.time(),
        }


def detect_camera(host_id, alias, persist=True):
    """Which video node captures on this host, and does it support the configured mode?

    The webcam half of the same question the bridge probe answers. Both are "what is actually
    plugged into this machine", and neither should be something an operator types.
    """
    prof = PROFILES.get(host_id)
    if prof is None:
        return
    expected_device_uuid = prof.device_uuid
    _ = alias
    with _lock:
        marker = state[host_id].get("_device_uuid")
        if marker not in (None, expected_device_uuid):
            return
        state[host_id]["_device_uuid"] = expected_device_uuid
        state[host_id]["camera"] = {"status": "detecting"}
    rc, f = 1, {}
    capture = ""
    try:
        with _target_operation_lease(host_id, expected_device_uuid):
            current = PROFILES.get(host_id)
            if current is None or current.device_uuid != expected_device_uuid:
                return
            # Prefer the saved node for dashboard presentation. The launch path separately
            # requires complete typed probe evidence and a privacy-safe endpoint fingerprint.
            trusted_device = current.video_device
            rc, f = control.ssh_probe_camera(
                current.alias, trusted_device, current.video_width,
                current.video_height, current.video_format, current.video_fps,
                current.target_fingerprint_sha256)
            capture = f.get("capture") or ""
            if not re.fullmatch(r"/dev/video[0-9]+", str(capture)):
                capture = ""

            if capture and persist and capture != current.video_device:
                # The DEVICE NODE is authoritative when the configured one enumerates nothing: a
                # UVC camera exposes several /dev/videoN with the same name and only one of them
                # captures, so this is not a preference anyone can express by looking.
                def persist_camera(entries):
                    for e in entries:
                        if e.device_uuid == expected_device_uuid:
                            e.video_device = capture
                            platform_profile.invalidate_source_readiness(
                                e,
                                "detected USB capture node changed; probe the physical source "
                                "again",
                                source="v4l2",
                            )
                            return

                # As with bridge discovery, the probe result and its registry reconciliation are
                # one target operation. A manual save must run entirely before or after both.
                platform_profile.mutate_registry(persist_camera)
    except ValidationError as exc:
        rc, f = 1, {"error": str(exc)}
        capture = ""

    if host_removed(host_id, expected_device_uuid):
        return
    with _lock:
        if state[host_id].get("_device_uuid") != expected_device_uuid:
            return
        state[host_id]["camera"] = {
            "status": (
                "ok" if capture else "incomplete" if f.get("incomplete")
                else "ambiguous" if f.get("ambiguous") else "failed"
            ),
            "device": capture, "card": f.get("card"), "nodes": f.get("nodes") or [],
            "modes": f.get("modes") or [], "supported": f.get("supported"),
            "capture_devices": f.get("capture_devices") or [],
            "failed_nodes": f.get("failed_nodes") or [],
            "v4l2ctl": f.get("v4l2ctl"), "at": time.time(),
        }


def maybe_detect_source(host_id, alias, reachable):
    """Kick a detection when this host needs one, at most one at a time.

    ONE function for both front-ends, because it is one question -- "what is plugged in" -- and the
    arming rules are identical. Re-armed when a host goes away, so a machine that is re-cabled or
    has a camera swapped while it is down is re-detected when it comes back, which is exactly when
    that is likely to have happened. NOT re-armed by a front-end change: flipping the dropdown is
    not a cabling event.
    """
    prof = PROFILES.get(host_id)
    if not prof:
        return
    key, fn = ("bridge", detect_bridge) if prof.source == "roce" else \
              ("camera", detect_camera) if prof.source == "v4l2" else (None, None)
    if key is None:
        return
    if not _reserve_remote_activity(host_id):
        return
    with _lock:
        st = state[host_id].get(key)
        if not reachable:
            if st:
                state[host_id][key] = None   # re-arm; it will be re-detected on return
            _release_remote_activity(host_id)
            return
        failures = max(1, int((st or {}).get("failures") or 1)) \
            if isinstance(st, dict) else 1
        hsb_retry_delay = min(
            HSB_DISCOVERY_RETRY_MAX_S,
            HSB_DISCOVERY_RETRY_BASE_S * (2 ** min(failures - 1, 4)),
        )
        retry_failed_hsb = (
            key == "bridge" and isinstance(st, dict) and st.get("status") == "failed"
            and time.time() - float(st.get("at") or 0) >= hsb_retry_delay
        )
        if (st is not None and not retry_failed_hsb) or (host_id, key) in _bridge_inflight:
            _release_remote_activity(host_id)
            return
        _bridge_inflight.add((host_id, key))

    def run():
        try:
            fn(host_id, alias)
        finally:
            with _lock:
                _bridge_inflight.discard((host_id, key))
            _release_remote_activity(host_id)

    threading.Thread(target=run, daemon=True).start()


# Kept as the old name so nothing that imported it breaks; the behaviour is now source-agnostic.
maybe_detect_bridge = maybe_detect_source


def host_probe(alias, nvsmi_index, target_fingerprint_sha256=""):
    """One ssh round-trip for the two host facts the dashboard needs:

    - is the desktop (display manager -> Xorg/shell/NoMachine) running? It renders on the
      measurement GPU and is the dominant source of latency spikes, so it is a first-class control.
    - how loaded is the measurement GPU? utilization.gpu is the fraction of time ANY kernel is
      resident, i.e. the AI branch's duty cycle -- the number that revealed the antagonist only
      reaches ~10%. Power vs its cap gives a second, independent read on how hard it is working.

    Returns (graphics_on|None, gpu_dict). graphics_on is None when SSH fails or the display manager
    reports a state other than exact active/inactive; reachability travels independently in
    gpu_dict.
    """
    # Third line: is the MPS control daemon up? Like the desktop this is host state the dashboard
    # should reflect rather than assume, so the button can show what is actually true.
    # Query EVERY GPU, not just the measurement one. The T7000 has two (Thor iGPU + RTX PRO 6000)
    # and reporting a single anonymous "GPU" hid that entirely -- which matters because the whole
    # iGPU-graphics plan turns on there being a second device to move work onto.
    try:
        guard = control.target_fingerprint_guard(target_fingerprint_sha256)
    except ValueError:
        return None, None
    # First line: the desktop's state. Which service owns it is host policy (gdm3, lightdm, sddm),
    # so ask systemd which unit is the display manager instead of naming gdm, which reports a live
    # desktop as inactive on every non-GNOME host and would attest the wrong thing.
    cmd = (guard + "dm=$(systemctl show display-manager.service -p Id --value 2>/dev/null "
           "|| true); case \"$dm\" in ''|display-manager.service) echo inactive ;; "
           "*) systemctl is-active \"$dm\" 2>/dev/null || true ;; esac; "
           "nvidia-smi "
           "--query-gpu=index,uuid,name,utilization.gpu,power.draw,power.max_limit,clocks.gr,clocks.mem "
           "--format=csv,noheader,nounits 2>/dev/null || true; "
           # Clock-lock state. Unlocked clocks move with load and temperature, so every latency
           # number carries that variation and an A/B can end up measuring a clock difference
           # rather than the change under test -- worth showing, not burying.
           #
           # Two mechanisms because these are genuinely different devices, and neither driver
           # exposes a "-lgc is applied" flag (applications-clocks is deprecated and
           # clocks_event_reasons does not cover it):
           #   Tegra integrated : devfreq min_freq == max_freq is a real hardware-level answer
           #   discrete / GB10  : no queryable flag, so our own service is the honest authority
           "G=/sys/class/devfreq/gpu-gpc-0; "
           "[ -e $G/min_freq ] && echo \"devfreq:$(cat $G/min_freq):$(cat $G/max_freq)\" "
           "|| echo devfreq:none; "
           "(systemctl is-active determinism-clocks.service 2>/dev/null "
           "| sed 's/^/clocklock:/') || true; "
           "printf 'bootid:'; cat /proc/sys/kernel/random/boot_id 2>/dev/null || true; "
           "printf 'clocknow:'; date +%s 2>/dev/null || true; "
           "sed 's/^/clockevidence:/' /run/determinism-lab/clock-lock-v1.tsv 2>/dev/null || true; "
           "(pgrep -f nvidia-cuda-mps-control >/dev/null && echo mps:on || echo mps:off); "
           "(uname -v 2>/dev/null | grep -qi PREEMPT_RT && echo rt:yes || echo rt:no); "
           # Is the two-process build actually present on this machine? The UI used to decide
           # this from a hardcoded per-host table whose comment said critical_path_distributed only exists
           # where the HSB stack is. That stopped being true the moment the webcam host built
           # it, and the button stayed greyed out on a machine that runs the topology fine.
           # Ask the host instead -- it costs nothing, this ssh already happens every 5 s.
           "(test -x ~/determinism-lab/build/apps/critical_path_distributed/critical_path_distributed "
           "&& echo dist:yes || echo dist:no)")
    try:
        out = subprocess.run(
            control.ssh_argv(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6")
            + [cmd],
            capture_output=True, text=True, timeout=12,
        ).stdout.strip().splitlines()
    except (subprocess.SubprocessError, OSError):
        return None, None
    if not out:
        return None, None
    graphics_state = out[0].strip()
    graphics = (True if graphics_state == "active" else
                False if graphics_state == "inactive" else None)
    mps_daemon = any(l.strip() == "mps:on" for l in out)
    distributed_built = any(l.strip() == "dist:yes" for l in out)
    rt_kernel = any(l.strip() == "rt:yes" for l in out)

    # One entry per physical GPU, in nvidia-smi order, each carrying its name so the UI can say
    # WHICH device a number belongs to instead of just "GPU".
    gpus = []
    for line in out[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5 or not parts[0].isdigit():
            continue

        def num(i):
            try:
                return float(parts[i])
            except (ValueError, IndexError):
                return None

        util, power, power_max = num(3), num(4), num(5)
        sm_clk, mem_clk = num(6), num(7)
        if util is None:
            continue
        entry = {"index": int(parts[0]), "uuid": parts[1],
                 "name": parts[2], "util": int(util)}
        if power is not None:
            entry["power"] = int(power)
        if power_max is not None:
            entry["power_max"] = int(power_max)
        # A Tegra integrated GPU answers N/A here; that absence is what tells us to fall back to
        # devfreq for its clock state rather than any per-host assumption.
        if sm_clk is not None:
            entry["sm_mhz"] = int(sm_clk)
        if mem_clk is not None:
            entry["mem_mhz"] = int(mem_clk)
        gpus.append(entry)

    # Back-compat: `gpu` stays the MEASUREMENT device so existing callers keep working.
    gpu = {}
    for g in gpus:
        if g["index"] == nvsmi_index:
            gpu = {k: v for k, v in g.items() if k not in ("index", "name")}
            break
    # Clock-lock summary for the MEASUREMENT GPU specifically -- the other device's clocks do not
    # affect the numbers we publish.
    #
    # Which source to trust is decided by what the device itself reports, not by a host table: a
    # GPU that gives nvidia-smi a clock is a discrete/SBSA part, and one that answers N/A is the
    # Tegra integrated GPU whose clocks live in devfreq. On a two-GPU host devfreq therefore
    # describes the OTHER GPU, which is why it is only consulted when nvidia-smi came up empty.
    devfreq = next((l.strip() for l in out if l.strip().startswith("devfreq:")), "devfreq:none")
    service_locked = any(l.strip() == "clocklock:active" for l in out)
    measured = next((g for g in gpus if g["index"] == nvsmi_index), None)

    clocks = {"locked": False, "sm_mhz": None, "mem_mhz": None, "how": None,
              "evidence_status": "missing_or_mismatched"}
    df_lo = df_hi = None
    parts = devfreq.split(":")
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        df_lo, df_hi = int(parts[1]) // 1_000_000, int(parts[2]) // 1_000_000

    sm = measured.get("sm_mhz") if measured else None
    current_boot = next((line.split(":", 1)[1].strip() for line in out
                         if line.startswith("bootid:")), "")
    try:
        clock_now = int(next((line.split(":", 1)[1].strip() for line in out
                             if line.startswith("clocknow:")), "0"))
    except ValueError:
        clock_now = 0
    expected_profiles = {
        ("nvidia-smi", "rtx-pro-6000-v1"): (2325, 13365),
        ("nvidia-smi", "gb10-v1"): (2400, None),
        ("devfreq", "thor-1242-v1"): (1242, None),
    }
    attested = {}
    for line in out:
        if not line.startswith("clockevidence:"):
            continue
        fields = line[len("clockevidence:"):].split("\t")
        if len(fields) != 10 or fields[0] != "v1":
            continue
        _version, boot_id, backend, index, gpu_uuid, name_b64, profile, target_sm, \
            target_mem, applied_unix = fields
        expected = expected_profiles.get((backend, profile))
        try:
            index_value = int(index)
            target_sm_value = int(target_sm)
            target_mem_value = None if target_mem == "-" else int(target_mem)
            applied_value = int(applied_unix)
            decoded_name = base64.b64decode(name_b64, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError, binascii.Error):
            continue
        if (expected != (target_sm_value, target_mem_value)
                or boot_id != current_boot or clock_now <= 0
                or not 0 <= clock_now - applied_value <= 86400):
            continue
        key = (backend, index_value, gpu_uuid, decoded_name,
               target_sm_value, target_mem_value)
        attested[key] = {
            "schema": "determinism-lab/clock-lock/v1",
            "boot_id": boot_id,
            "backend": backend,
            "gpu_index": index_value,
            "gpu_uuid": gpu_uuid,
            "gpu_name": decoded_name,
            "profile": profile,
            "target_sm_mhz": target_sm_value,
            "target_mem_mhz": target_mem_value,
            "applied_unix_s": applied_value,
        }

    def have_attestation(backend, target_sm, target_mem=None):
        if not measured:
            return False
        return attested.get((backend, nvsmi_index, measured.get("uuid"),
                             measured.get("name"), target_sm, target_mem))

    # Does devfreq describe the MEASURED GPU? Match on the reported clock rather than on the
    # device's name: on a two-GPU host devfreq belongs to the integrated part, and comparing the
    # frequency says so directly, where a name test ("is it a Thor?") is the kind of per-host
    # assumption that goes stale the moment a new platform arrives.
    if df_hi is not None and (sm is None or abs(sm - df_hi) <= 1):
        # min == max is a real lock: the governor has no range left to move within.
        attested_devfreq = have_attestation("devfreq", df_hi)
        locked = bool(service_locked and df_lo == df_hi and attested_devfreq)
        clocks.update(sm_mhz=df_hi, how="devfreq+attested", locked=locked,
                      evidence_status="verified" if locked else "missing_or_mismatched",
                      attestation=attested_devfreq if locked else None)
    elif sm is not None:
        profiles = [(2325, 13365), (2400, None)]
        attested_profile = next((have_attestation("nvidia-smi", *profile)
                                 for profile in profiles
                                 if have_attestation("nvidia-smi", *profile)), None)
        locked = service_locked and attested_profile is not None
        clocks.update(sm_mhz=sm, mem_mhz=measured.get("mem_mhz"),
                      how="service+attested", locked=locked,
                      evidence_status="verified" if locked else "missing_or_mismatched",
                      attestation=attested_profile if locked else None)

    gpu["_gpus"] = gpus
    gpu["_reachable"] = True
    gpu['_mps'] = mps_daemon
    gpu['_dist'] = distributed_built
    gpu['_clocks'] = clocks
    gpu['_rt'] = rt_kernel
    return graphics, gpu


def _store_host_probe(host_id, device_uuid, attempted, graphics, gpu, observed_at=None):
    """Commit one actual probe; a quiet-race skip deliberately preserves prior evidence."""
    with _lock:
        st = state[host_id]
        if st.get("_device_uuid") != _worker_device_uuid(device_uuid):
            return False
        if not attempted:
            return True
        # GDM is the first fact read by the compound remote probe. Use the controller time from
        # before that command started, not its completion time: later nvidia-smi/clock queries can
        # consume most of the SSH timeout, and must not make an old GDM read look post-capture.
        probe_observed_at = (
            observed_at if (not isinstance(observed_at, bool)
                            and isinstance(observed_at, (int, float))
                            and math.isfinite(observed_at) and observed_at >= 0)
            else time.time()
        )
        previous_at = st.get("graphics_observed_at")
        graphics_is_newest = not (
            not isinstance(previous_at, bool)
            and isinstance(previous_at, (int, float))
            and math.isfinite(previous_at)
            and previous_at >= probe_observed_at
        )
        # A completed probe can wait to publish while a graphics control acquires the device
        # lease. Never let that older observation overwrite the control's newer verified state.
        if graphics_is_newest:
            st["graphics"] = graphics
            st["graphics_observed_at"] = probe_observed_at
            st["graphics_observation_source"] = (
                "host_probe" if type(graphics) is bool else
                "host_probe_unknown_gdm" if (gpu or {}).get("_reachable") else
                "host_probe_failed"
            )
        st["reachable"] = bool((gpu or {}).get("_reachable"))
        gpu_clean = {k: v for k, v in (gpu or {}).items()
                     if k not in ("_mps", "_gpus", "_dist", "_clocks", "_reachable")}
        st["gpu"] = gpu_clean
        st["mps_daemon"] = (gpu or {}).get("_mps")
        st["gpus"] = (gpu or {}).get("_gpus") or []
        st["distributed_built"] = (gpu or {}).get("_dist")
        st["clocks"] = (gpu or {}).get("_clocks") or {}
        st["rt_kernel"] = (gpu or {}).get("_rt") if gpu is not None else None
    return True


@dataclass(frozen=True)
class _PendingRun:
    generation: int
    newest: str
    config: dict
    not_before: float = 0.0


class _RunHandoff:
    """Latest-run handoff whose claim/retry operations cannot erase a newer generation."""

    def __init__(self):
        self._lock = threading.Lock()
        self._generation = 0
        self._pending = None
        self._refresh = False

    def announce(self, newest, config):
        with self._lock:
            self._generation += 1
            self._pending = _PendingRun(self._generation, newest, config)
            return self._pending

    def claim(self, *, now=None):
        when = time.monotonic() if now is None else now
        with self._lock:
            pending = self._pending
            if pending is None or pending.not_before > when:
                return None
            self._pending = None
            return pending

    def retry(self, pending, *, delay=0.0, now=None):
        when = time.monotonic() if now is None else now
        with self._lock:
            # A poller announcement after this worker's claim always wins. In particular, a quiet
            # retry of run A must never overwrite newly discovered run B.
            if self._pending is not None and self._pending.generation > pending.generation:
                return False
            self._pending = replace(pending, not_before=when + max(0.0, delay))
            return True

    def request_refresh(self):
        with self._lock:
            self._refresh = True

    def consume_refresh(self):
        with self._lock:
            refresh = self._refresh
            self._refresh = False
            return refresh


class _CustomReadRetries:
    """Bound transient custom-artifact retries while keeping validation failures terminal."""

    def __init__(self, maximum=CUSTOM_ARTIFACT_READ_RETRIES):
        self.maximum = maximum
        self.path = None
        self.failures = 0

    def failed(self, handoff, pending, *, refresh_sidecar=False, now=None):
        if pending.newest != self.path:
            self.path = pending.newest
            self.failures = 0
        self.failures += 1
        if self.failures > self.maximum:
            return "exhausted"
        if refresh_sidecar:
            handoff.request_refresh()
            return "scheduled"
        delay = min(2.0, 0.25 * (2 ** (self.failures - 1)))
        return ("scheduled" if handoff.retry(pending, delay=delay, now=now)
                else "superseded")

    def succeeded(self, path):
        self.path = None
        self.failures = 0


def run_poller(host_id, alias, rdir, switch, device_uuid=None):
    """Blocking-ssh run-detection, on its own thread so the tail READER never stalls
    (previously the ssh ls/cat calls froze the chart ~0.5 s every few seconds)."""
    cur = None
    while True:
        # Removed from the lab? Then stop, before the PROFILES lookup below would raise.
        if host_removed(host_id, device_uuid):
            return
        if switch.consume_refresh():
            cur = None
        # The WHOLE loop stands down during a quiet window, not just the GPU probe. `latest_run`
        # is an ssh carrying an `ls` and a `cat` -- the same class of 5 s burst, on the same
        # device, for run-detection nobody is waiting on while the driver is measuring a point it
        # launched itself.
        if is_quiet(host_id):
            cur = None  # force the current run to be re-announced so its killed tail is reopened
            time.sleep(1.0)
            continue
        if not _reserve_remote_activity(host_id):
            time.sleep(0.1)
            continue
        try:
            with _target_operation_lease(
                    host_id, _worker_device_uuid(device_uuid)):
                prof = PROFILES.get(host_id)
                newest, cfg = latest_run(
                    alias, rdir, host_id,
                    prof.target_fingerprint_sha256 if prof else "")
        except ValidationError:
            newest, cfg = None, {}
        finally:
            _release_remote_activity(host_id)
        if newest and newest != cur and sidecar_ready_for_announce(cfg):
            cur = newest
            switch.announce(newest, cfg)  # picked up by the reader
        # HOST_PROBE IS THE EXPENSIVE HALF of this loop -- an ssh carrying nvidia-smi and a
        # handful of small reads, on the machine whose latency tail is the measurement. The
        # env switch exists to measure how much it actually costs (set it to 0 and re-run the
        # same experiment); it is not a supported operating mode, because without it the UI
        # loses GPU utilisation, the clock-lock state and the UNLOCKED flag that says a result
        # is not comparable.
        graphics_probe_attempted = False
        graphics_probe_started_at = None
        if GPU_POLL_ENABLED and _reserve_remote_activity(host_id):
            graphics_probe_attempted = True
            graphics_probe_started_at = time.time()
            try:
                with _target_operation_lease(
                        host_id, _worker_device_uuid(device_uuid)):
                    prof = PROFILES[host_id]
                    g, gpu = host_probe(
                        alias, prof.nvsmi_index, prof.target_fingerprint_sha256)
            except (ValidationError, KeyError):
                g, gpu = None, None
            finally:
                _release_remote_activity(host_id)
        else:
            g, gpu = None, None
        # Cabling detection, once per host per time it comes up. NOT on a timer: a cable does not
        # move while nobody is at the bench, and this costs a container start. Doing it here rather
        # than behind a button is the point -- the warning it produces ("the bridge address
        # changed, so your camera channel is probably wrong") is only useful to somebody who is
        # NOT already thinking about cabling, and a button is only ever pressed by somebody who is.
        if not _worker_state_current(host_id, device_uuid):
            return
        if graphics_probe_attempted:
            maybe_detect_source(
                host_id, alias, reachable=bool((gpu or {}).get("_reachable")))
        # A quiet-mode race can deny this probe after the outer quiet check. Retain the last
        # verified observation in that case; "probe skipped" is not evidence of "unknown".
        if not _store_host_probe(
                host_id, device_uuid, graphics_probe_attempted, g, gpu,
                graphics_probe_started_at):
            return
        time.sleep(5)


def _decode_record_file(encoded, role):
    try:
        raw = base64.b64decode((encoded or "").strip(), validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        return [], f"{role} metrics base64 is invalid: {exc}"
    if len(raw) % metrics_wire.RECORD_SIZE:
        return [], (f"{role} metrics has {len(raw)} bytes, not a multiple of "
                    f"wire-v{metrics_wire.VERSION} record size {metrics_wire.RECORD_SIZE}")
    records = []
    for offset in range(0, len(raw), metrics_wire.RECORD_SIZE):
        record = metrics_wire.RECORD.unpack_from(raw, offset)
        try:
            record = (metrics_wire.validate_ai_record_tuple(record) if role == "ai"
                      else metrics_wire.validate_critical_record_tuple(record))
        except ValueError as exc:
            return [], f"{role} record {offset // metrics_wire.RECORD_SIZE} is invalid: {exc}"
        records.append(record)
    if role == "ai":
        try:
            records = metrics_wire.validate_ai_record_sequence(records)
        except ValueError as exc:
            return [], f"AI record sequence is invalid: {exc}"
    else:
        try:
            records = metrics_wire.validate_critical_record_sequence(records)
        except ValueError as exc:
            return [], f"critical record sequence is invalid: {exc}"
    return records, ""


def read_run_files(alias, critical_path, ai_path="", expected_records=0,
                   expected_ai_records=0, timeout=240, max_records=200000,
                   cancel_event=None, target_fingerprint_sha256=""):
    """Capture fixed-N role windows with one remote size snapshot and one SSH transfer.

    For a benchmark point the controller has already waited through settling and stopped its live
    tails.  This command snapshots the aligned byte length of both role files, waits for exactly N
    *new* accepted records after those baselines, and transfers only those records.  The AI
    AI waits for one additional post-snapshot record.  That first accepted record is an excluded
    counter baseline; the following N records are the latency sample set.  This yields an exact
    drop delta between accepted samples without pretending the cumulative counter was sampled at
    the file-size snapshot itself.

    A call with ``expected_records == 0`` retains the compatibility behavior used by
    ``read_run_file``: retrieve the bounded tail of an already-finished critical file.
    """
    try:
        guard = control.target_fingerprint_guard(target_fingerprint_sha256)
        alias = control.validate_ssh_target(alias)
    except ValueError as exc:
        return {"critical": [], "ai": [], "errors": [str(exc)]}
    if not critical_path or not re.fullmatch(r"[A-Za-z0-9_./~+\-]+", critical_path):
        return {"critical": [], "ai": [], "errors": ["critical run path is missing or unsafe"]}
    if ai_path and not re.fullmatch(r"[A-Za-z0-9_./~+\-]+", ai_path):
        return {"critical": [], "ai": [], "errors": ["AI run path is unsafe"]}
    rec = metrics_wire.RECORD_SIZE
    try:
        critical_count = int(expected_records or 0)
        ai_count = int(expected_ai_records or 0)
        limit = int(max_records)
    except (TypeError, ValueError):
        return {"critical": [], "ai": [], "errors": ["record counts must be integers"]}
    if critical_count < 0 or ai_count < 0 or limit < 1:
        return {"critical": [], "ai": [], "errors": ["record counts must be non-negative"]}
    if critical_count > limit or ai_count > limit:
        return {"critical": [], "ai": [],
                "errors": [f"requested capture exceeds the {limit}-record safety bound"]}
    if ai_count and not ai_path:
        return {"critical": [], "ai": [],
                "errors": ["AI records were requested without an AI role path"]}
    want_bytes = critical_count * rec
    ai_transfer_bytes = (ai_count + 1) * rec if ai_count else 0
    max_bytes = limit * rec
    # Public bounds cap this below 28 hours (50k samples at 1 fps plus headroom). Do not silently
    # truncate a valid low-FPS request at ten minutes; the local SSH wait is cancellable below.
    wait_s = max(1, min(100_300, int(timeout or 240)))
    if critical_count:
        ai_baseline = (
            f"ai_size=$(stat -c%s {ai_path} 2>/dev/null || echo 0); "
            f"ai_base=$((ai_size / {rec} * {rec})); "
            f"ai_prefix=$(( {ai_count} > 0 ? 1 : 0 )); ai_start=$ai_base; "
            f"ai_need=$((ai_base + {ai_transfer_bytes})); "
            if ai_path else
            "ai_base=0; ai_prefix=0; ai_start=0; ai_need=0; ")
        ai_short = (f"[ $(stat -c%s {ai_path} 2>/dev/null || echo 0) -lt $ai_need ]"
                    if ai_count else "false")
        command = (
            f"critical_size=$(stat -c%s {critical_path} 2>/dev/null || echo 0); "
            f"critical_base=$((critical_size / {rec} * {rec})); "
            f"critical_need=$((critical_base + {want_bytes})); "
            + ai_baseline
            + f"end=$(( $(date +%s) + {wait_s} )); "
            + f"while {{ [ $(stat -c%s {critical_path} 2>/dev/null || echo 0) "
              f"-lt $critical_need ] || {ai_short}; }} "
            + "&& [ $(date +%s) -lt $end ]; do sleep 1; done; "
            + "printf 'DLWINDOW:1\\nDLCRIT:'; "
            + f"tail -c +$((critical_base + 1)) {critical_path} 2>/dev/null "
              f"| head -c {want_bytes} | base64 -w0; "
            + "printf '\\nDLAIPREFIX:%s\\nDLAI:' $ai_prefix; "
            + (f"[ {ai_count} -eq 0 ] || tail -c +$((ai_start + 1)) {ai_path} 2>/dev/null "
               f"| head -c {ai_transfer_bytes} | base64 -w0; "
               if ai_path else "true; ")
            + "printf '\\nDLEND\\n'")
    else:
        command = (
            "printf 'DLWINDOW:0\\nDLCRIT:'; "
            f"tail -c {max_bytes} {critical_path} 2>/dev/null | base64 -w0; "
            "printf '\\nDLAIPREFIX:0\\nDLAI:'; "
            + (f"[ ! -f {ai_path} ] || tail -c {max_bytes} {ai_path} 2>/dev/null "
               "| base64 -w0; " if ai_path else "true; ")
            + "printf '\\nDLEND\\n'")
    try:
        p = subprocess.Popen(
            control.ssh_argv(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8")
            + [guard + command], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + wait_s + 30
        while True:
            try:
                stdout, stderr = p.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                cancelled = cancel_event is not None and cancel_event.is_set()
                if not cancelled and time.monotonic() < deadline:
                    continue
                p.terminate()
                try:
                    stdout, stderr = p.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    stdout, stderr = p.communicate()
                if cancelled:
                    return {"critical": [], "ai": [], "errors": ["capture cancelled"]}
                return {"critical": [], "ai": [], "errors": ["SSH metrics read timed out"]}
    except (subprocess.SubprocessError, OSError) as exc:
        return {"critical": [], "ai": [], "errors": [f"SSH read failed: {exc}"]}
    if p.returncode:
        return {"critical": [], "ai": [],
                "errors": [(stderr or "remote metrics read failed").strip()[-1000:]]}
    match = re.fullmatch(
        r"DLWINDOW:([01])\nDLCRIT:(.*)\nDLAIPREFIX:([01])\nDLAI:(.*)\nDLEND\n?",
        stdout or "", re.S)
    if not match:
        return {"critical": [], "ai": [], "errors": ["remote metrics response was truncated"]}
    critical, critical_error = _decode_record_file(match.group(2), "critical")
    ai, ai_error = _decode_record_file(match.group(4), "ai")
    return {"critical": critical, "ai": ai,
            "capture_window": ("post-baseline-fixed-n" if match.group(1) == "1"
                               else "full-file-tail"),
            "ai_prefix_records": int(match.group(3)),
            "errors": [error for error in (critical_error, ai_error) if error]}


def read_run_file(alias, path, max_records=200000):
    """Compatibility reader for one already-finished critical file."""
    return read_run_files(alias, path, max_records=max_records).get("critical", [])


def run_file_path(alias, rdir, host_id, target_fingerprint_sha256=""):
    """Newest run file for a host, as an absolute path on the device."""
    try:
        guard = control.target_fingerprint_guard(target_fingerprint_sha256)
        p = subprocess.run(
            control.ssh_argv(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8")
            + [guard + f"ls -t {rdir}/run_*_host{host_id}.bin 2>/dev/null | head -1"],
            capture_output=True, text=True, timeout=25)
        return (p.stdout or "").strip()
    except (subprocess.SubprocessError, OSError, ValueError):
        return ""


def read_current_run(host_id, samples=None, fps=None, timeout=None):
    """Quiet-capture callback using the run path already authenticated by its sidecar."""
    host = HOSTS.get(host_id)
    if not host:
        return {"critical": [], "ai": [], "errors": ["host was removed"]}
    alias, rdir = host
    with _lock:
        st = state.get(host_id) or {}
        critical = st.get("run_file") or ""
        manifest = dict(st.get("config") or {})
        expected_run_id = st.get("run_id")
    prof = PROFILES.get(host_id)
    fingerprint = prof.target_fingerprint_sha256 if prof else ""
    # Bench has already timed the settle interval from the first critical record.  The remote
    # reader now snapshots both role-file sizes and captures records produced strictly afterwards,
    # so no FPS-derived estimate or replay of pre-window records is needed here.
    _ = fps
    expected = int(samples or 0)
    expect_ai = bool(manifest.get("load") or manifest.get("show_depth"))
    ai_path = f"{rdir}/ai_host{host_id}.bin" if expect_ai else ""
    result = read_run_files(alias, critical, ai_path, expected_records=expected,
                            expected_ai_records=expected if expect_ai else 0,
                            timeout=timeout or bench.CAPTURE_TIMEOUT,
                            cancel_event=getattr(globals().get("BENCH"), "_stop", None),
                            target_fingerprint_sha256=fingerprint)
    result["run_id"] = expected_run_id
    return result


# Hosts whose worker threads are running. Not a list of who is IN the lab -- the registry is that,
# and it is the one that can change under us.
_WATCHED = {}  # host_id -> (immutable device_uuid, ssh alias, results directory)
_watch_lock = threading.Lock()


def ensure_watched(host_id):
    """Start this host's workers unless something is already watching it. Idempotent.

    Returns True if this call started them, so a caller can say so.
    """
    with _watch_lock:
        profile = PROFILES.get(host_id)
        if profile is None:
            return False
        identity = _watch_identity(profile)
        if _WATCHED.get(host_id) == identity:
            return False
        _WATCHED[host_id] = identity
    with _lock:
        if state[host_id].get("_device_uuid") != profile.device_uuid:
            state[host_id] = state.default_factory()
            state[host_id]["_device_uuid"] = profile.device_uuid
    alias, rdir = HOSTS[host_id]
    # Three positional arguments are the long-standing worker adapter contract; host_worker reads
    # the immutable UUID captured in _WATCHED so injected adapters remain source-compatible.
    threading.Thread(target=host_worker, args=(host_id, alias, rdir), daemon=True).start()
    return True


def watch_registry(only=None, period=5.0):
    """Keep the set of watched hosts in step with the registry, for as long as we run.

    THE REGISTRY IS WHO IS IN THE LAB. Workers used to be started in exactly two places -- once at
    startup, and later in the add route -- which quietly made "is this machine watched?" depend on
    HOW it was registered rather than on whether it is registered:

      - added by a dashboard running older code: never watched, and since `reachable` comes from a
        poll only a worker performs, the device read "unreachable" forever while being perfectly
        reachable. Restarting was the only cure, and nothing said so;
      - written into registry.json by hand, or by a script, or by another process: same;
      - removed and re-added: its first workers have exited by then, so it needs new ones.

    Reconciling instead of enumerating-once makes the registry the single answer, whoever wrote it.
    The loop is cheap -- a dict comparison against a file the process already reads constantly --
    and `only` preserves --hosts, which is a deliberate subset and not a stale view.
    """
    while True:
        reconcile_watchers(only)
        time.sleep(period)


def reconcile_watchers(only=None):
    """One pass of the above. Separate so it can be called directly, and tested without a loop."""
    for host_id in sorted(PROFILES):
        if only is not None and host_id not in only:
            continue
        if ensure_watched(host_id):
            p = PROFILES[host_id]
            print(f"[dashboard] now watching host {host_id}:{p.name} ({p.alias})", flush=True)
    # Forget hosts that have left, so that re-adding one starts fresh workers rather than trusting
    # threads that have already returned.
    with _watch_lock:
        for host_id, watch_identity in list(_WATCHED.items()):
            profile = PROFILES.get(host_id)
            if profile is None or _watch_identity(profile) != watch_identity:
                _WATCHED.pop(host_id, None)


def host_worker(host_id, alias, rdir, device_uuid=None):
    """Reader: only reads the tail pipe (no ssh calls here), so it stays smooth."""
    device_uuid = device_uuid or _WATCHED.get(host_id)
    switch = _RunHandoff()
    custom_read_retries = _CustomReadRetries()
    threading.Thread(target=_supervised(run_poller, 'run_poller', host_id, device_uuid),
                     args=(host_id, alias, rdir, switch, device_uuid), daemon=True).start()
    threading.Thread(target=_supervised(ai_tail_worker, 'ai_tail', host_id, device_uuid),
                     args=(host_id, alias, rdir, device_uuid), daemon=True).start()
    tail = reader = None
    buf = b""
    rec = metrics_wire.RECORD_SIZE
    expected_device_uuid = _worker_device_uuid(device_uuid)
    while True:
        # Removed from the lab? Kill the tail on the way out. This is the thread that owns the
        # `ssh ... tail -f` for this host, and an orphaned one keeps streaming from the device
        # forever -- the exact leak _LIVE_TAILS exists to prevent at shutdown.
        if host_removed(host_id, device_uuid):
            if tail:
                _stop_tail(tail)
            print(f"[host_worker] host {host_id} removed; worker stopping", flush=True)
            return
        pend = switch.claim()
        if pend is not None:
            if not _worker_state_current(host_id, device_uuid):
                return
            newest, cfg = pend.newest, pend.config
            if tail:
                _stop_tail(tail)
            tail = reader = None
            buf = b""
            if newest.endswith(".hspan"):
                read_error = None
                refresh_sidecar = False
                try:
                    if not isinstance(cfg, dict) or cfg.get("_manifest_error"):
                        refresh_sidecar = True
                        raise host_span_ingest.HostSpanIngestError(
                            str(cfg.get("_manifest_error") if isinstance(cfg, dict)
                                else "sidecar missing")
                        )
                    if not _reserve_remote_activity(host_id):
                        # A quiet capture on this host has priority. Re-announce the finalized
                        # artifact after the quiet window rather than transferring during it.
                        switch.retry(pend, delay=0.2)
                        continue
                    try:
                        with _target_operation_lease(host_id, expected_device_uuid):
                            prof = PROFILES.get(host_id)
                            artifact = read_host_span_artifact(
                                alias, newest,
                                target_fingerprint_sha256=(
                                    prof.target_fingerprint_sha256 if prof else ""),
                            )
                    finally:
                        _release_remote_activity(host_id)
                except (ValidationError, host_span_ingest.HostSpanIngestError) as exc:
                    read_error = exc

                if read_error is not None:
                    retry = custom_read_retries.failed(
                        switch, pend, refresh_sidecar=refresh_sidecar)
                    if retry != "exhausted":
                        if retry == "scheduled":
                            print(f"[host {host_id}] RETRYING custom artifact "
                                  f"{Path(newest).name}: {read_error}", flush=True)
                        continue
                    if not _mark_host_span_run_invalid(
                            host_id, expected_device_uuid, newest, read_error):
                        return
                    print(f"[host {host_id}] SKIPPING custom artifact {Path(newest).name} "
                          f"after {CUSTOM_ARTIFACT_READ_RETRIES} retries: {read_error}",
                          flush=True)
                    continue

                try:
                    ingested = host_span_ingest.ingest_host_span(
                        cfg, artifact, artifact_name=Path(newest).name,
                        expected_host_id=host_id,
                        expected_device_uuid=expected_device_uuid,
                    )
                except host_span_ingest.HostSpanIngestError as exc:
                    # These bytes were transferred successfully; schema/hash/catalog/cardinality
                    # failures are deterministic and must not trigger repeated remote reads.
                    if not _mark_host_span_run_invalid(
                            host_id, expected_device_uuid, newest, exc):
                        return
                    print(f"[host {host_id}] SKIPPING custom artifact {Path(newest).name}: "
                          f"{exc}", flush=True)
                    continue

                custom_read_retries.succeeded(newest)
                with _lock:
                    st = state[host_id]
                    if st.get("_device_uuid") != expected_device_uuid:
                        return
                    apply_host_span_run_state(st, ingested, newest)
                continue

            manifest_status, manifest_error, normalized = validate_sidecar(cfg, host_id, newest)
            with _lock:
                st = state[host_id]
                if st.get("_device_uuid") != expected_device_uuid:
                    return
                st["compute"].clear()
                st["host_path"].clear()
                st["transport"].clear()
                st["prep"].clear()
                st["frame_prep_gpu"].clear()
                st["ai"].clear()
                st["ai_inline"] = False
                st["frames"].clear()
                st["custom_spans"] = {}
                st["custom_stats"] = {}
                st["custom_qualification"] = None
                st["custom_dropped_records"] = 0
                st["artifact_finalized"] = False
                st["run_id"] = normalized.get("run_id") or cfg.get("run_id")
                st["run_file"] = newest
                st["config"] = normalized
                st["manifest_status"] = manifest_status
                st["manifest_error"] = manifest_error
                st["activation_evidence"] = {
                    "critical": "pending",
                    "ai": ("pending" if normalized.get("load") or normalized.get("show_depth")
                           else "not_requested"),
                    "camera_viewer": ("unknown" if normalized.get("show_camera")
                                      else "not_requested"),
                    "depth_viewer": ("unknown" if normalized.get("show_depth")
                                     else "not_requested"),
                }
                if manifest_status == "verified":
                    # A verified new run supersedes an older immediate launcher failure.  The
                    # attempted command remains available in Logs; only the stale failure state is
                    # cleared.
                    st["last_launch_error"] = None
                    st["last_launch_error_at"] = None
                    app_id = normalized["application_id"]
                    app = descriptor_catalog.application_descriptor(app_id)
                    # Effective sidecar wins over remembered launch intent. This also handles an
                    # app started by labctl or by hand, where no dashboard launch flag exists.
                    st["application_id"] = app_id
                    st["runner_adapter"] = app["runner_adapter"]
                    st["distributed"] = normalized["topology"] == "distributed"
            with _lock:
                st = state[host_id]
                if st.get("_device_uuid") != expected_device_uuid:
                    return
                st["run_max"] = 0.0
                st["run_max_host_path"] = 0.0
                st["run_max_transport"] = 0.0
                st["run_max_prep"] = 0.0
                st["run_max_ai"] = 0.0
                st["run_started_at"] = None
                st["last_frame"] = None
                st["gap_count"] = 0
                st["ai_accepted"] = 0
                st["ai_admission_drops"] = 0
                st["last_ai_aux"] = None
                st["clock_anchor"] = None
                st["clock_last"] = None
                st["readout"].clear()
                st["xmit"].clear()
                st["invalid_records"] = 0
            # A wire-format mismatch does NOT fail loudly -- it silently misaligns every record
            # and produces plausible-looking nonsense (epoch timestamps read as latencies). So
            # check the version the app recorded before trusting a byte of it.
            if manifest_status == "invalid":
                print(f"[host {host_id}] SKIPPING run {cfg.get('run_id')}: {manifest_error}. "
                      "Rebuild the app if this is a stale sidecar/wire contract.", flush=True)
                continue
            try:
                prof = PROFILES.get(host_id)
                guard = control.target_fingerprint_guard(
                    prof.target_fingerprint_sha256 if prof else "")
                tail = _track_tail(subprocess.Popen(
                    control.ssh_argv(
                        alias, "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5")
                    + [guard + f"tail -f -c +1 {newest}"], stdout=subprocess.PIPE))
                reader = PipeReader(tail.stdout)
            except (OSError, subprocess.SubprocessError, ValueError):
                _stop_tail(tail)
                tail = reader = None
                switch.request_refresh()
                time.sleep(1)
                continue
        # QUIET WINDOW: tear the stream down entirely rather than merely ignoring what it sends.
        # The cost is the ssh channel forwarding and encrypting records on the DEVICE, so reading
        # and discarding here would pay it in full for nothing.
        if is_quiet(host_id):
            if tail:
                _stop_tail(tail)
                tail = reader = None
                buf = b""
                switch.request_refresh()
            _ack_quiet(host_id, "critical")
            time.sleep(0.3)
            continue
        if not tail:
            time.sleep(0.5)
            continue
        try:
            chunk = reader.get(0.3)
        except (OSError, ValueError):
            chunk = b""
        if chunk is None:
            continue
        if chunk == b"":
            _stop_tail(tail)
            tail = reader = None
            switch.request_refresh()
            time.sleep(0.2)
            continue
        buf += chunk
        n = len(buf) // rec
        if n:
            if not _worker_state_current(host_id, device_uuid):
                _stop_tail(tail)
                return
            now = time.time()
            readiness_details = None
            with _lock:
                st = state[host_id]
                if st.get("_device_uuid") != expected_device_uuid:
                    _stop_tail(tail)
                    return
                valid = []
                for i in range(n):
                    raw = metrics_wire.RECORD.unpack_from(buf, i * rec)
                    try:
                        valid.append(metrics_wire.validate_critical_record_tuple(raw))
                    except ValueError:
                        st["invalid_records"] += 1
                if not valid:
                    buf = buf[n * rec:]
                    continue
                sequenced = []
                previous_frame = st["last_frame"]
                for record in valid:
                    if previous_frame is not None and record[0] <= previous_frame:
                        st["invalid_records"] += 1
                        continue
                    sequenced.append(record)
                    previous_frame = record[0]
                valid = sequenced
                if not valid:
                    buf = buf[n * rec:]
                    continue
                evidence = st["activation_evidence"]
                evidence_changed = evidence.get("critical") != "ready"
                evidence["critical"] = "ready"
                if any(record[5] > 0 for record in valid) and evidence.get("ai") != "ready":
                    evidence["ai"] = "ready"
                    evidence_changed = True
                if st["run_started_at"] is None:
                    st["run_started_at"] = now
                warming = (now - st["run_started_at"]) < DISCARD_SECONDS
                # A benchmark capture, if one is armed for this run, gets its own longer settle
                # window (bench.SETTLE_SECONDS) than the display one. The display window only has
                # to keep the first frame's CUDA init off the chart; a benchmark sample set has to
                # be defensible, so the two are deliberately different numbers.
                cap = BENCH.capture_for(host_id, st["run_id"])
                if cap is not None and (now - st["run_started_at"]) < bench.SETTLE_SECONDS:
                    cap = None
                for record in valid:
                    _f, t0, t1, tf, t2, ai, _aux, tm, frame_prep_gpu_ns = record
                    # Sensor frame indices are consecutive; a jump means frames the pipeline
                    # never processed -- i.e. the critical path could not keep up with the
                    # camera. Surfaced in the UI so an over-heavy kernel is obvious.
                    prev_f = st["last_frame"]
                    if prev_f is not None and _f > prev_f + 1:
                        st["gap_count"] += int(_f - prev_f - 1)
                    st["last_frame"] = _f
                    if warming:
                        continue  # discard this run's warmup/settling window entirely
                    # t1->t2 is the comparison-grade host path. tf is only an asynchronous enqueue
                    # boundary: the two component series are useful diagnostics but do not claim
                    # that preparation completed at tf or that tf->t2 is kernel-only.
                    have_tf = tf > 0
                    pr = tr = a = None
                    c = ((t2 - tf) if have_tf else (t2 - t1)) / 1e6  # milliseconds
                    host_path = (t2 - t1) / 1e6
                    st["host_path"].append(host_path)
                    st["compute"].append(c)
                    if have_tf:
                        pr = (tf - t1) / 1e6
                        st["prep"].append(pr)
                        if pr > st["run_max_prep"]:
                            st["run_max_prep"] = pr
                    frame_prep_gpu = (frame_prep_gpu_ns / 1e6
                                      if frame_prep_gpu_ns > 0 else None)
                    if frame_prep_gpu is not None:
                        st["frame_prep_gpu"].append(frame_prep_gpu)
                    if ai > 0:
                        st["ai_inline"] = True
                        a = ai / 1e6
                        st["ai"].append(a)
                        if a > st["run_max_ai"]:
                            st["run_max_ai"] = a
                    st["frames"].append(_f)
                    if c > st["run_max"]:
                        st["run_max"] = c
                    if host_path > st["run_max_host_path"]:
                        st["run_max_host_path"] = host_path
                    # t1-t0 exists when the source provides t0. It is same-anchor elapsed time for
                    # synthetic data, but only an experimental cross-clock observation for HSB.
                    if t0 > 0:
                        tr = (t1 - t0) / 1e6  # milliseconds
                        st["transport"].append(tr)
                        if tr > st["run_max_transport"]:
                            st["run_max_transport"] = tr
                        # Drift anchors. Deliberately the FIRST and LAST record rather than a
                        # per-frame average: a frequency ratio is best measured over the longest
                        # interval available, because endpoint noise divides away.
                        if st["clock_anchor"] is None:
                            st["clock_anchor"] = (t0, t1)
                        st["clock_last"] = (t0, t1)
                    # Only HSB tm-t0 is physical Sensor Readout: both stamps use the FPGA clock.
                    # Synthetic tm is producer completion, not sensor readout. t1-tm crosses
                    # clocks for HSB and remains a diagnostic rather than a latency metric.
                    readout = None
                    effective_source = st["config"].get("effective_source")
                    if effective_source == "hsb" and tm > 0 and t0 > 0:
                        readout = (tm - t0) / 1e6
                        st["readout"].append(readout)
                        st["xmit"].append((t1 - tm) / 1e6)
                    if cap is not None:
                        cap.feed(
                            _f, prev_f, c, pr, tr, a, now,
                            readout=readout, frame_prep_gpu=frame_prep_gpu,
                            metric_diagnostics=bench.timestamp_diagnostics(
                                t0, t1, tm, effective_source),
                        )
                st["last_rx"] = now
                if evidence_changed:
                    readiness_details = {
                        "run_id": st.get("run_id"),
                        "manifest_status": st.get("manifest_status"),
                        "activation": activation_view(st),
                    }
            buf = buf[n * rec :]
            if readiness_details:
                platform_profile.mark_application_data_ready(
                    host_id, readiness_details, expected_device_uuid=expected_device_uuid)


def clock_health(st):
    """How fast the host's clock is running relative to the sensor bridge's, in ppm.

    Source-to-memory subtracts an FPGA stamp from a host stamp. The camera emits at a fixed rate,
    so between two frames the FPGA advances by dt0 and the host by dt1; if the clocks ticked alike
    that ratio would be exactly 1, however far apart they are set. The ratio isolates rate error
    from offset, but neither rate nor PTP offset establishes the receiver event represented by t1.

    1 ppm = 1 us/second = 86 ms/day of latency that is not there. Measured here: 0.36-2.6 ppm.

    Needs a long baseline to be meaningful -- over a few seconds, ordinary stamp jitter swamps a
    part-per-million effect -- so this stays None until the run has enough span.
    """
    a, b = st.get("clock_anchor"), st.get("clock_last")
    if not a or not b:
        return {}
    span_fpga, span_host = b[0] - a[0], b[1] - a[1]
    # Ten minutes, not two. The estimate is a ratio of two endpoint timestamps, so a stamp jitter
    # of j over a span T shows up as a rate error of j/T: ~0.1 ms of jitter over 2 minutes is
    # ~0.8 ppm, which is LARGER than the effect being measured. Shipped at 2 minutes first and the
    # reading flipped sign between 2 and 22 minutes on the same run -- pure estimator noise
    # presented as a measurement, which is the failure this whole investigation was about.
    # 10 minutes puts the noise floor near 0.13 ppm, comfortably under the 0.36-2.6 ppm seen here.
    MIN_SPAN_NS = 600 * 1_000_000_000
    if span_fpga < MIN_SPAN_NS:
        return {"ppm": None, "span_s": round(span_fpga / 1e9, 1), "ready": False,
                "needs_s": 600}
    ppm = (span_host / span_fpga - 1.0) * 1e6
    return {
        "ppm": round(ppm, 3),
        "span_s": round(span_fpga / 1e9, 1),
        "ready": True,
        # The headline consequence, which is what makes a part-per-million number mean anything.
        "ms_per_day": round(ppm * 86.4, 1),
        # Accumulated cross-clock rate error since this run's start. The inherited offset and event
        # boundary are not knowable here, so this is diagnostic evidence, not a latency correction.
        "drift_this_run_ms": round((span_host - span_fpga) / 1e6, 3),
    }


def host_view(host_id):
    """The few live facts the benchmark driver needs, as a plain dict.

    Deliberately narrow: the driver decides when a point is ready to capture and what provenance
    to stamp on the result, and nothing else about the dashboard should be reachable from it.
    """
    with _lock:
        st = state.get(host_id)
        if st is None:
            return {}
        now = time.time()
        started = st["run_started_at"]
        live = (now - st["last_rx"]) < 3.0 and started is not None \
            and (now - started) >= DISCARD_SECONDS
        cfg = st["config"]
        profile = PROFILES.get(host_id)
        provenance_keys = (
            "run_uuid", "device_uuid", "start_unix_ns", "engine_path", "engine_sha256",
            "image_id", "image_digest", "schema_version", "wire_version", "application_id",
            "git_revision", "git_dirty", "binary_sha256", "deployment_manifest_sha256",
            "gpu_uuid", "gpu_name", "cuda_driver_version", "kernel_release",
            "ptp_locked", "ptp_warm_start", "ptp_offset_ns",
        )
        return {
            "status": "live" if live else "not-live",
            "run_id": st["run_id"],
            "run_started_at": started,
            "clocks": dict(st["clocks"] or {}),
            "source": metrics_wire.SOURCE_NAMES.get(cfg.get("source"), "?"),
            "gpu": metrics_wire.GPU_NAMES.get(cfg.get("gpu_target"), "?"),
            "graphics_enabled": st["graphics"],
            "graphics_observed_at": st.get("graphics_observed_at"),
            "graphics_observation_source": st.get("graphics_observation_source"),
            "last_launch_command": st.get("last_launch_command"),
            "last_launch_log_token": st.get("last_launch_log_token"),
            "last_launch_error": st.get("last_launch_error"),
            "last_launch_error_at": st.get("last_launch_error_at"),
            "fps": cfg.get("fps"),
            "deadline_ms": cfg.get("deadline_ms"),
            "effective_config": dict(cfg),
            "manifest_status": st.get("manifest_status"),
            "manifest_error": st.get("manifest_error"),
            "activation": activation_view(st),
            "provenance": {key: cfg.get(key) for key in provenance_keys if cfg.get(key) is not None},
            "readiness": dict(profile.readiness or {}) if profile else {},
        }


def benchmark_store_dir(registry_path):
    """Namespace durable benchmark state by the canonical registry identity."""
    registry = Path(registry_path).resolve()
    default_registry = (REPO_ROOT / "dashboard" / "registry.json").resolve()
    suffix = "" if registry == default_registry else "-" + hashlib.sha256(
        str(registry).encode("utf-8")
    ).hexdigest()[:16]
    return REPO_ROOT / "results" / ("benchmarks" + suffix)


@contextlib.contextmanager
def _benchmark_operation_lease(host_ids):
    """Lease every physical target and revalidate slot identity after waiting."""
    profiles = platform_profile.profiles()
    missing = [hid for hid in host_ids if hid not in profiles]
    if missing:
        raise ValidationError(f"benchmark target(s) no longer registered: {missing}")
    keys = []
    for hid in host_ids:
        profile = profiles[hid]
        # Queue/result edits share this controller-state key with a run, but ordinary live probes
        # do not. This prevents a second dashboard from changing the queue under an active run
        # without making harmless controller-only edits contend with SSH tail/probe activity.
        keys.append("benchmark-state:" + profile.device_uuid)
        keys.append("device-uuid:" + profile.device_uuid)
        if profile.target_fingerprint_sha256:
            keys.append("target-fingerprint:" + profile.target_fingerprint_sha256)
    expected = {hid: profiles[hid].device_uuid for hid in host_ids}
    with DeviceOperationLease(
            platform_profile.REGISTRY_PATH, keys, owner_token=_dashboard_lease_owner()):
        current = platform_profile.profiles()
        changed = [hid for hid, device_uuid in expected.items()
                   if hid not in current or current[hid].device_uuid != device_uuid]
        if changed:
            raise ValidationError(
                f"benchmark target identity changed while waiting for its lease: {changed}")
        yield


def _new_bench():
    return bench.Bench(
        launch=lambda hid, act, cfg: launch(hid, act, cfg),
        host_state=host_view,
        # Quiet capture: the stream comes down for the length of a benchmark point and the
        # samples are read from the run file afterwards. See _QUIET above.
        quiet=(quiet_begin, quiet_end) if QUIET_CAPTURE else None,
        # DETERMINISM_LAB_QUIET_CAPTURE=0 falls back to the measurably noisier streamed path.
        read_records=read_current_run if QUIET_CAPTURE else None,
        host_name=lambda hid: getattr(platform_profile.profiles().get(hid), "name",
                                      f"host {hid}"),
        host_identity=lambda hid: (
            {"device_uuid": platform_profile.profiles()[hid].device_uuid,
             "name": platform_profile.profiles()[hid].name}
            if hid in platform_profile.profiles() else
            {"device_uuid": f"removed-host:{hid}", "name": f"host {hid}"}),
        sensitive_values=lambda: [
            value for profile in platform_profile.profiles().values()
            for value in (profile.alias, control.resolve_address(profile.alias), profile.hsb_ip)
            if value
        ],
        operation_lease=_benchmark_operation_lease,
        current_readiness=platform_profile.current_readiness_evidence,
        collect_runtime_log=collect_runtime_log,
        graphics_attestation_required=True,
        store_dir=benchmark_store_dir(platform_profile.REGISTRY_PATH),
    )


def configure_benchmark_store():
    """Rebind import-time state after direct ``server.py --registry`` argument parsing."""
    global BENCH
    if "BENCH" in globals() and (getattr(BENCH, "run", None) or {}).get("active"):
        raise RuntimeError("cannot change registry while a benchmark is active")
    BENCH = _new_bench()
    return BENCH


BENCH = _new_bench()


def snapshot():
    now = time.time()
    out = {"t": now, "hosts": {}}
    with _lock:
        for host_id, st in state.items():
            compute = list(st["compute"])
            host_path = list(st["host_path"])
            cfg = st["config"]
            knob_bits = cfg.get("knobs", 0)
            knobs = [k for k, b in metrics_wire.KNOB_BITS.items() if knob_bits & b]

            data_recent = (now - st["last_rx"]) < 3.0
            past_warmup = (st["run_started_at"] is not None
                           and (now - st["run_started_at"]) >= DISCARD_SECONDS)
            if data_recent and past_warmup:
                status = "live"
            elif data_recent and not past_warmup:
                status = "starting"  # receiving, but discarding the warmup window
            elif (now - st["starting_requested_at"]) < START_GRACE:
                status = "starting"  # start/restart requested, app still coming up (PTP sync)
            else:
                status = "offline"

            s = stats(compute)
            if s and st["run_max"] > 0:
                s["max"] = round(st["run_max"], 1)  # historical worst-case this run (post-warmup)

            st_h = stats(host_path)
            if st_h and st["run_max_host_path"] > 0:
                st_h["max"] = round(st["run_max_host_path"], 1)

            transport = list(st["transport"])
            st_t = stats(transport)
            if st_t and st["run_max_transport"] > 0:
                st_t["max"] = round(st["run_max_transport"], 1)

            prep = list(st["prep"])
            st_p = stats(prep)
            if st_p and st["run_max_prep"] > 0:
                st_p["max"] = round(st["run_max_prep"], 1)

            frame_prep_gpu = list(st["frame_prep_gpu"])
            st_frame_prep_gpu = stats(frame_prep_gpu)

            ai_series = list(st["ai"])
            st_ai = stats(ai_series)
            if st_ai and st["run_max_ai"] > 0:
                st_ai["max"] = round(st["run_max_ai"], 1)

            # Fall back to the host's configured front-end only while no run has been seen
            # yet, so the row stays stable across offline/live instead of flickering.
            run_source = metrics_wire.SOURCE_NAMES.get(cfg.get("source"))
            if st.get("runner_adapter") == "host-span-artifact":
                run_source = {"synthetic": "sim", "v4l2": "usb"}.get(
                    cfg.get("effective_source")
                )
            if run_source is None:
                # No run seen yet: fall back to what the host is CONFIGURED for, so the row stays
                # stable across offline/live instead of flickering. The registry's `source` is the
                # cabling ("v4l2"/"sim"/"roce"); the wire's is the receiver that ran.
                configured = PROFILES[host_id].source
                run_source = {"v4l2": "usb", "sim": "sim"}.get(configured, "roce")
            # Source-to-memory needs a source-side t0. V4L2 has none; synthetic uses a common host
            # anchor; HSB crosses FPGA and host clocks and is therefore always experimental.
            transport_available = run_source != "usb"
            effective_source = cfg.get("effective_source")
            if effective_source is None:
                effective_source = {"usb": "v4l2", "sim": "sim"}.get(run_source, "hsb")
            readout_available = effective_source == "hsb"

            out["hosts"][host_id] = {
                "monitoring_paused": is_quiet(host_id),
                "monitoring_pause_reason": quiet_reason(host_id),
                "status": status,
                "online": status == "live",  # kept for button enable/disable
                "source": run_source,
                "gpu": metrics_wire.GPU_NAMES.get(cfg.get("gpu_target"), "?"),
                "camera_mode": cfg.get("camera_mode", 0),
                "show_camera": bool(cfg.get("show_camera", False)),
                "show_depth": bool(cfg.get("show_depth", False)),
                "distributed": (cfg.get("topology") == "distributed"
                                if cfg.get("topology") else st["distributed"]),
                "application_id": (cfg.get("application_id") or st.get("application_id") or
                                   descriptor_catalog.application_id_for_topology(
                                       st["distributed"])),
                "runner_adapter": st.get("runner_adapter"),
                # Which antagonist model is selected, and which this build offers. Sent as a list
                # so the UI never has to keep its own copy of the model set in step with ours.
                "ai_model": st["ai_model"] or DEFAULT_AI_MODEL,
                "ai_models": AI_MODELS,
                # The machine's own description: device family, front-end, green-context geometry
                # and the measured N-body SM floor. Sent for the same reason ai_models is -- so
                # the browser never keeps a second copy of a fact that lives here. index.html used
                # to carry three per-host tables of its own, one of which had to stay in step with
                # the server's across a language boundary, with nothing checking that it did.
                "profile": PROFILES[host_id].ui_dict() if host_id in PROFILES else None,
                # Whether the two-process build EXISTS here, probed from the host rather than
                # assumed. None while unprobed, so the UI can fall back instead of greying out a
                # capability the machine may well have.
                "distributed_built": st["distributed_built"],
                "capabilities": {
                    "distributed_built": st["distributed_built"],
                    "rt_kernel": st.get("rt_kernel"),
                    "rt_available": st.get("rt_kernel") is True,
                    "greenctx": bool(PROFILES[host_id].greenctx) if host_id in PROFILES else False,
                    "nvsmi_index": (PROFILES[host_id].nvsmi_index
                                    if host_id in PROFILES else None),
                    "graphics_separate_gpu": len(st.get("gpus") or []) > 1,
                },
                "mps": st["mps"],
                "mps_running": st.get("mps_daemon"),
                "knobs": knobs,
                "run_id": st["run_id"],
                "run_uuid": cfg.get("run_uuid"),
                "device_uuid": (PROFILES[host_id].device_uuid if host_id in PROFILES else None),
                "manifest_status": st.get("manifest_status"),
                "manifest_error": st.get("manifest_error"),
                "activation": activation_view(st),
                "effective_config": dict(cfg),
                "fps": cfg.get("fps"),
                "deadline_ms": cfg.get("deadline_ms"),
                "invalid_records": st.get("invalid_records", 0),
                "gaps": st["gap_count"],
                "ai_accepted": int(st.get("ai_accepted") or 0),
                "ai_admission_drops": int(st.get("ai_admission_drops") or 0),
                "ai_admission_drop_pct": (
                    round(100.0 * int(st.get("ai_admission_drops") or 0)
                          / (int(st.get("ai_accepted") or 0)
                             + int(st.get("ai_admission_drops") or 0)), 2)
                    if (int(st.get("ai_accepted") or 0)
                        + int(st.get("ai_admission_drops") or 0)) else 0.0),
                "graphics_enabled": st["graphics"],
                "graphics_observed_at": st.get("graphics_observed_at"),
                "graphics_observation_source": st.get("graphics_observation_source"),
                "last_launch_command": st.get("last_launch_command"),
                "last_launch_log_token": st.get("last_launch_log_token"),
                "last_launch_error": st.get("last_launch_error"),
                "last_launch_error_at": st.get("last_launch_error_at"),
                "reachable": st.get("reachable") is True,
                "gpu_load": st["gpu"],
                "gpus": st["gpus"],
                # Clock-lock state of the measurement GPU. Surfaced because an unlocked GPU
                # silently invalidates comparisons, and the locks are runtime-only -- a reboot
                # reverts a host to its governor with nothing else to indicate it.
                "clocks": st["clocks"],
                "kernel": cfg.get("kernel", "roi"),
                "bodies": cfg.get("bodies", 65536),
                "ai_input_size": cfg.get("ai_input_size", 714),
                "stats": s,  # back-compat alias for compute
                "stats_host_path": st_h,
                "stats_compute": s,
                "stats_transport": st_t,
                "stats_prep": st_p,
                "stats_frame_prep_gpu": st_frame_prep_gpu,
                "stats_ai": st_ai,
                "chart_frames": list(st["frames"])[-CHART:],
                "chart_host_path": [round(x, 3) for x in host_path[-CHART:]],  # ms
                "chart_compute": [round(x, 3) for x in compute[-CHART:]],  # ms
                "chart_transport": [round(x, 3) for x in transport[-CHART:]],  # ms
                "chart_readout": [round(x, 3) for x in list(st["readout"])[-CHART:]],
                "chart_prep": [round(x, 3) for x in prep[-CHART:]],  # ms
                "chart_frame_prep_gpu": [round(x, 3) for x in frame_prep_gpu[-CHART:]],
                "chart_ai": [round(x, 3) for x in ai_series[-CHART:]],  # ms
                # The source timestamp observation exists on HSB and synthetic sources and never
                # on V4L2. Its qualification is source-specific and travels with benchmark rows.
                #
                # Derived from the source the RUN actually reported, not from a static per-host
                # table. That table encodes "the Spark is a webcam machine", which stopped being
                # true the moment its image gained the RoCE front-end: once its ConnectX is
                # cabled it will report roce, and a hardcoded False would hide a measurement it
                # genuinely has. Same class of assumption as the hardcoded source/gpu_target
                # that made the Mini claim RoCE.
                "transport_available": transport_available,
                "readout_available": readout_available,
                # What the bridge said about itself, detected once per time this host came up.
                # None while nothing has been asked yet; the UI shows that as "detecting".
                "bridge": st.get("bridge"),
                # The webcam equivalent: which node captures, and whether the configured mode is
                # one the camera actually offers.
                "camera": st.get("camera"),
                # Cross-clock rate diagnostics plus the HSB same-clock readout decomposition.
                "clock": clock_health(st),
                "stats_readout": (stats(list(st["readout"])) if readout_available else {}),
                "stats_xmit": stats(list(st["xmit"])),         # t1-tm, crosses clocks
                # The preparation-enqueue diagnostic exists wherever the app stamps tf.
                "prep_available": True,
                "frame_prep_gpu_available": bool(frame_prep_gpu),
                # Available from either source: the in-process channel (single-process build)
                # or the AI process's own metrics file read over ssh (distributed build).
                "ai_available": True,
            }
            # Custom applications are finite, observe-only artifacts. Their metric fields are
            # catalog-defined and therefore cannot be hard-coded into this collector. Publish the
            # same stats_/chart_ shape used by built-in spans so generated browser descriptors can
            # render a newly catalogued application without another collector edit.
            host_payload = out["hosts"][host_id]
            for field, values in (st.get("custom_spans") or {}).items():
                host_payload[f"stats_{field}"] = dict(
                    (st.get("custom_stats") or {}).get(field) or {}
                )
                host_payload[f"chart_{field}"] = [round(value, 6) for value in values[-CHART:]]
            host_payload["host_span_qualification"] = (
                dict(st["custom_qualification"])
                if isinstance(st.get("custom_qualification"), dict) else None
            )
            host_payload["host_span_dropped_records"] = int(
                st.get("custom_dropped_records") or 0
            )
            host_payload["artifact_finalized"] = st.get("artifact_finalized") is True
    # Outside the state lock: the benchmark registry has its own, and taking them nested in two
    # different orders from two different threads is how a dashboard deadlocks at 3am.
    for host_id in out["hosts"]:
        out["hosts"][host_id]["bench"] = BENCH.snapshot(host_id)
    return out


def launch(host_id, action, body):
    """Thin wrapper: bind this process's HOSTS/state/lock to control.launch.

    The body of this moved to control.py -- acting on a device is a different job from serving a
    page, and it is the one where a fault leaves a camera held open rather than a chart blank.
    The wrapper stays because bench.py and /control both call `launch(host_id, action, body)`
    and neither should have to know about the singletons.
    """
    result = control.launch(host_id, action, body, HOSTS, state, _lock)
    if isinstance(result, dict) and result.get("repair_required") is True:
        platform_profile.mark_runtime_repair_required(host_id, result)
    return result


def install_tail_reaping():
    """Kill our `ssh tail -f` children on the way out.

    Lives here because the tails are collector's -- it spawns them -- but has to be INSTALLED by
    whoever owns the process, which is now server.py. Without it, killing the dashboard orphans
    one ssh per host and they keep streaming from the devkits forever; four were found alive
    after a few restarts.
    """
    atexit.register(_reap_tails)
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, lambda *_a: (_reap_tails(), sys.exit(0)))


if __name__ == "__main__":
    print("collector.py is the data layer, not the entry point. Run:  python3 server.py")
    sys.exit(1)
