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
import os
import select
import atexit
import sys
import base64
import signal
import subprocess
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

import bench
import control
import metrics_wire

WINDOW = 2000
CHART = 600
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
# Set DETERMINISM_LAB_GPU_POLL=0 to silence the 5 s host probe. For MEASURING the
# dashboard's own footprint -- see docs/findings/dashboard_footprint_on_measured_hosts.md.
GPU_POLL_ENABLED = os.environ.get("DETERMINISM_LAB_GPU_POLL", "1") != "0"
# Quiet capture: benchmark points measure with this host's live stream down. On by
# default; =0 restores the streamed path, for measuring what that path costs.
QUIET_CAPTURE = os.environ.get("DETERMINISM_LAB_QUIET_CAPTURE", "1") != "0"

# ---------------------------------------------------------------------------------------------
# QUIET CAPTURE: hosts whose live stream is suspended because a benchmark point is being measured.
#
# MEASURED, not assumed. The continuous `tail -f` -- an ssh channel encrypting and forwarding every
# metrics record as the app writes it -- costs the measured machine ~0.10 ms on critical-compute
# p50 and ~0.15 ms on p99. That is larger than the 5 s host probe's effect on the same statistics,
# which was the opposite of the prediction; see docs/findings/dashboard_footprint_on_measured_hosts.md.
#
# A benchmark point is exactly the run whose numbers get published, so for the duration of its
# capture window the dashboard stops streaming from that host and reads the run file afterwards
# instead. The app is already writing the whole run to disk; nothing is lost but the live chart,
# and only for that host, and only while it is measuring.
_QUIET = set()
_quiet_lock = threading.Lock()


def quiet_begin(host_id):
    """Suspend this host's live stream. Returns once the tail is actually down."""
    with _quiet_lock:
        _QUIET.add(host_id)


def quiet_end(host_id):
    with _quiet_lock:
        _QUIET.discard(host_id)


def is_quiet(host_id):
    with _quiet_lock:
        return host_id in _QUIET

# Every per-host fact now lives in ONE place. See platform_profile.py for what belongs there and
# what deliberately does not (anything the machine can report about itself).
#
# This file used to carry seven host-keyed dicts and index.html carried three more -- ten tables,
# in two languages, describing the same machines. Two of them had to agree ACROSS that boundary
# and nothing checked it, which is how the Mini ended up missing from the green-context table and
# K3 became a silent no-op on that host.
import platform_profile
from platform_profile import PROFILES, greenctx_split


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
AI_MODELS = ["DA3-SMALL", "DA3-BASE"]
DEFAULT_AI_MODEL = "DA3-BASE"

# Engine paths, HSB cabling, green-context geometry, the measured N-body SM floor and the
# nvidia-smi index all moved to platform_profile.py, where each machine is described once. The
# reasoning that used to live in these comments moved with them.

_lock = threading.Lock()
# Every `ssh ... tail -f` we spawn, so they can be reaped on exit. Without this, killing the
# aggregator orphans one ssh per host, and they keep streaming from the devkits forever -- they
# accumulate silently across restarts (four were found alive after a few restarts).
_LIVE_TAILS = set()


def host_removed(host_id):
    """True once this host is no longer in the registry.

    Worker threads are started per host at startup and OUTLIVE the host. Settings -> Remove
    deletes the registry entry; PROFILES resolves live, by design, so that adding a machine does
    not need a restart -- which means the very next `PROFILES[host_id]` in a worker raises
    KeyError. Supervised, that turned into a 5-second crash-restart loop printing the same
    traceback forever, for a device the operator had deliberately removed.

    A removed host is a NORMAL end of life for these threads, not a failure, so they check this
    and return rather than being killed by an exception that reads like a bug.
    """
    return host_id not in PROFILES


def _supervised(fn, name, host_id=None):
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
            if host_id is not None and host_removed(host_id):
                print(f"[{name}] host {host_id} removed; worker stopping", flush=True)
                return
            try:
                fn(*args, **kwargs)
                return
            except Exception:
                # Losing the race is expected: the entry can disappear between the check above and
                # a PROFILES lookup inside fn. Same outcome, so do not call it a crash.
                if host_id is not None and host_removed(host_id):
                    print(f"[{name}] host {host_id} removed; worker stopping", flush=True)
                    return
                import traceback
                print(f"[{name}] worker crashed; restarting in 5s:", flush=True)
                traceback.print_exc()
                time.sleep(5)
    return wrapper


def _reap_tails(*_args):
    for proc in list(_LIVE_TAILS):
        try:
            proc.kill()
        except Exception:
            pass
    _LIVE_TAILS.clear()
DISCARD_SECONDS = 3.0  # discard each run's first seconds (frame-1 CUDA/TRT/Holoviz warmup,
#                        GPU clock ramp, settling). Steady-state by ~1s; 3s = margin. Tunable.
START_GRACE = 60.0  # after a start/restart request, show "starting" until data flows

state = defaultdict(
    lambda: {
        # Drift anchors: the FIRST and most recent (t0, t1) pair of this run. The frequency ratio
        # between the FPGA's clock and the host's is (dt1/dt0) over the longest interval available,
        # and it is what says whether photon->memory is a latency or an accumulating clock error.
        # Measured on this bench at 0.36-2.6 ppm, i.e. 30-220 ms of fake latency per day.
        "clock_anchor": None,   # (t0, t1) of the first post-warmup record
        "clock_last": None,     # (t0, t1) of the most recent record
        "readout": deque(maxlen=WINDOW),    # tm-t0, FPGA clock only -> drift-free
        "xmit": deque(maxlen=WINDOW),       # t1-tm, crosses clocks -> NOT drift-free
        "compute": deque(maxlen=WINDOW),    # tf-t2 (the application kernel alone)
        "transport": deque(maxlen=WINDOW),  # t1-t0 (photon->memory); HSB only (needs FPGA t0)
        "prep": deque(maxlen=WINDOW),       # t1-tf (CSI unpack + demosaic; ingestion work)
        "ai": deque(maxlen=WINDOW),         # AI-branch end-to-end; single-process build only
        "frames": deque(maxlen=WINDOW),
        "run_id": None,
        "config": {},
        "last_rx": 0.0,
        "run_max": 0.0,            # historical worst-case compute THIS run (post-warmup)
        "run_max_transport": 0.0,  # historical worst-case transport THIS run (post-warmup)
        "run_max_prep": 0.0,
        "run_max_ai": 0.0,
        "run_started_at": None,  # wall time of this run's first record
        "starting_requested_at": 0.0,  # wall time a start/restart was requested
        "graphics": None,   # is the desktop (gdm) running on this host? None = unknown yet
        "ai_inline": False,    # does the critical stream carry ai_ns itself (single-process)?
        "mps": False,          # was the last launch under CUDA MPS?
        "distributed": False,  # was the last launch the critical_path_distributed two-process build? The
        #                        app's sidecar does not carry this, so we remember what WE
        #                        launched. Goes stale if someone starts the app outside the
        #                        dashboard, which is the same caveat as any other launch flag.
        "last_frame": None,  # last sensor frame index seen (for drop detection)
        "gap_count": 0,      # frames the pipeline never delivered = it could not keep up
        "gpu": {},           # {util, power, power_max} of the measurement GPU (AI duty cycle)
        "gpus": [],          # every GPU on the host: [{index, name, util, power, power_max}]
        "distributed_built": None,  # is critical_path_distributed present? None = not probed yet
        "clocks": {},        # measurement GPU's clock-lock state; {} = not probed yet
        "ai_model": None,    # which Depth Anything model the last launch used. Like `distributed`
        #                      this is remembered from what WE launched, since the run sidecar
        #                      does not record it; goes stale if the app is started by hand.
    }
)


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


def latest_run(alias, rdir, host_id):
    """Return (bin_path, config_dict) for the newest run on a host, or (None, {})."""
    try:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", alias,
             f"ls -t {rdir}/run_*_host{host_id}.bin 2>/dev/null | head -1"],
            capture_output=True, text=True, timeout=12,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return None, {}
    if not out:
        return None, {}
    cfg = {}
    try:
        js = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", alias, f"cat {out[:-4]}.json"],
            capture_output=True, text=True, timeout=12,
        ).stdout.strip()
        cfg = json.loads(js) if js else {}
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    return out, cfg


def ai_tail_worker(host_id, alias, rdir):
    """Stream the AI branch's own metrics file, the same way the critical stream is read.

    In the distributed topology the AI branch is a separate process with its own file. This used
    to be POLLED from run_poller, which sleeps 5 s and already makes two other ssh round-trips per
    iteration -- so the AI chart advanced in ~5-10 s jumps while every other chart moved smoothly.
    Polling was never the right shape for it; it is a stream.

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
    rec = metrics_wire.RECORD_SIZE
    while True:
        # Removed from the lab? Stop, rather than re-opening an ssh to a device nobody is watching.
        if host_removed(host_id):
            return
        proc = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5", alias,
             # {path} is deliberately UNQUOTED: rdir starts with '~', which only the remote
             # shell can expand. Quoting it makes '~' a literal directory and the file is never
             # found -- the AI chart then shows nothing at all.
             f"tail -F -s 0.05 -c +1 {path} 2>/dev/null"],
            stdout=subprocess.PIPE,
        )
        _LIVE_TAILS.add(proc)
        buf = b""
        try:
            while True:
                chunk = proc.stdout.read(rec)
                if not chunk:
                    break
                buf += chunk
                n = len(buf) // rec
                if not n:
                    continue
                with _lock:
                    st = state[host_id]
                    # Ignore this stream entirely when the critical stream carries ai_ns itself
                    # (single-process build); there the value is already inline and authoritative.
                    if not st.get("ai_inline"):
                        # In the distributed build the AI branch is its own process writing its own
                        # file, so a benchmark capture has to be fed from here as well or the AI
                        # column would be empty for exactly the topology whose whole point is to
                        # separate the antagonist. These are not the same frames as the critical
                        # records -- the AI branch is soft real-time and free to fall behind -- so
                        # the AI row is a summary of the AI branch over the same wall-clock window,
                        # not a per-frame join. Same relationship the live charts already have.
                        started = st["run_started_at"]
                        cap = BENCH.capture_for(host_id, st["run_id"])
                        if cap is not None and (started is None
                                                or (time.time() - started) < bench.SETTLE_SECONDS):
                            cap = None
                        for i in range(n):
                            ai_ns = metrics_wire._RECORD.unpack_from(buf, i * rec)[5]
                            if ai_ns > 0:
                                a = ai_ns / 1e6
                                st["ai"].append(a)
                                if cap is not None:
                                    cap.data["ai"].append(a)
                                if a > st["run_max_ai"]:
                                    st["run_max_ai"] = a
                buf = buf[n * rec:]
        except Exception:
            pass
        finally:
            _LIVE_TAILS.discard(proc)
            try:
                proc.kill()
            except Exception:
                pass
        time.sleep(2)   # the file may simply not exist yet; retry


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
    stored = (prof.hsb_ip if prof else "") or ""
    with _lock:
        state[host_id]["bridge"] = {"status": "detecting"}
    rc, f = control.ssh_probe_bridge(alias, stored)
    found = f.get("bridge_ip") or ""
    moved = bool(found) and bool(stored) and found != stored

    if found and persist:
        entries = platform_profile.load_registry()
        changed = False
        for e in entries:
            if e.host_id != host_id:
                continue
            if e.hsb_ip != found:
                # The ADDRESS is authoritative: the bridge said it about itself, so nothing a
                # human typed can be more correct.
                e.hsb_ip = found
                changed = True
            sn = f.get("sensor_number")
            # The CAMERA is not. It is offered as a detected default when nothing is set, and
            # corrected when the cable has demonstrably moved -- but a value someone chose by hand
            # on a working bench is left alone, because the sensor_number mapping has been
            # confirmed on one port so far and a wrong camera setting is silent (link up, PTP
            # converged, receiver started, zero frames).
            if isinstance(sn, int) and (e.expander is None or moved) and e.expander != sn:
                e.expander = sn
                changed = True
        if changed:
            platform_profile.save_registry(entries)

    with _lock:
        state[host_id]["bridge"] = {
            "status": "ok" if found else "failed",
            "ip": found, "mac": f.get("bridge_mac"),
            "serial": f.get("serial_number"), "board": f.get("board_description"),
            "sensor_number": f.get("sensor_number"),
            "serving": f.get("serving"), "rate": f.get("delay_req_rate"),
            "iface": f.get("iface"), "ptp4l": f.get("ptp4l"),
            "moved": moved, "previous_ip": stored,
            "at": time.time(),
        }


def detect_camera(host_id, alias, persist=True):
    """Which video node captures on this host, and does it support the configured mode?

    The webcam half of the same question the bridge probe answers. Both are "what is actually
    plugged into this machine", and neither should be something an operator types.
    """
    prof = PROFILES.get(host_id)
    with _lock:
        state[host_id]["camera"] = {"status": "detecting"}
    rc, f = control.ssh_probe_camera(
        alias, prof.video_device if prof else "", prof.video_width if prof else 0,
        prof.video_height if prof else 0, prof.video_format if prof else "",
        prof.video_fps if prof else 0)
    capture = f.get("capture") or ""

    if capture and persist and prof and capture != prof.video_device:
        # The DEVICE NODE is authoritative when the configured one enumerates nothing: a UVC camera
        # exposes several /dev/videoN with the same name and only one of them captures, so this is
        # not a preference anyone can express by looking.
        entries = platform_profile.load_registry()
        for e in entries:
            if e.host_id == host_id:
                e.video_device = capture
        platform_profile.save_registry(entries)

    with _lock:
        state[host_id]["camera"] = {
            "status": "ok" if capture else "failed",
            "device": capture, "card": f.get("card"), "nodes": f.get("nodes") or [],
            "modes": f.get("modes") or [], "supported": f.get("supported"),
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
    with _lock:
        st = state[host_id].get(key)
        if not reachable:
            if st:
                state[host_id][key] = None   # re-arm; it will be re-detected on return
            return
        if st is not None or (host_id, key) in _bridge_inflight:
            return
        _bridge_inflight.add((host_id, key))

    def run():
        try:
            fn(host_id, alias)
        finally:
            with _lock:
                _bridge_inflight.discard((host_id, key))

    threading.Thread(target=run, daemon=True).start()


# Kept as the old name so nothing that imported it breaks; the behaviour is now source-agnostic.
maybe_detect_bridge = maybe_detect_source


def host_probe(alias, nvsmi_index):
    """One ssh round-trip for the two host facts the dashboard needs:

    - is the desktop (gdm -> Xorg/gnome-shell/NoMachine) running? It renders on the measurement
      GPU and is the dominant source of latency spikes, so it is a first-class control.
    - how loaded is the measurement GPU? utilization.gpu is the fraction of time ANY kernel is
      resident, i.e. the AI branch's duty cycle -- the number that revealed the antagonist only
      reaches ~10%. Power vs its cap gives a second, independent read on how hard it is working.

    Returns (graphics_on|None, gpu_dict). graphics_on is None only when the ssh itself failed,
    which the caller treats as "host unreachable".
    """
    # Third line: is the MPS control daemon up? Like gdm this is host state the dashboard should
    # reflect rather than assume, so the button can show what is actually true.
    # Query EVERY GPU, not just the measurement one. The T7000 has two (Thor iGPU + RTX PRO 6000)
    # and reporting a single anonymous "GPU" hid that entirely -- which matters because the whole
    # iGPU-graphics plan turns on there being a second device to move work onto.
    cmd = ("systemctl is-active gdm 2>/dev/null || true; "
           "nvidia-smi "
           "--query-gpu=index,name,utilization.gpu,power.draw,power.max_limit,clocks.gr,clocks.mem "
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
           "(pgrep -f nvidia-cuda-mps-control >/dev/null && echo mps:on || echo mps:off); "
           # Is the two-process build actually present on this machine? The UI used to decide
           # this from a hardcoded per-host table whose comment said critical_path_distributed only exists
           # where the HSB stack is. That stopped being true the moment the webcam host built
           # it, and the button stayed greyed out on a machine that runs the topology fine.
           # Ask the host instead -- it costs nothing, this ssh already happens every 5 s.
           "(test -x ~/determinism-lab/build/apps/critical_path_distributed/critical_path_distributed "
           "&& echo dist:yes || echo dist:no)")
    try:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", alias, cmd],
            capture_output=True, text=True, timeout=12,
        ).stdout.strip().splitlines()
    except (subprocess.SubprocessError, OSError):
        return None, {}
    if not out:
        return None, {}
    graphics = out[0].strip() == "active"
    mps_daemon = any(l.strip() == "mps:on" for l in out)
    distributed_built = any(l.strip() == "dist:yes" for l in out)

    # One entry per physical GPU, in nvidia-smi order, each carrying its name so the UI can say
    # WHICH device a number belongs to instead of just "GPU".
    gpus = []
    for line in out[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4 or not parts[0].isdigit():
            continue

        def num(i):
            try:
                return float(parts[i])
            except (ValueError, IndexError):
                return None

        util, power, power_max = num(2), num(3), num(4)
        sm_clk, mem_clk = num(5), num(6)
        if util is None:
            continue
        entry = {"index": int(parts[0]), "name": parts[1], "util": int(util)}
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

    clocks = {"locked": False, "sm_mhz": None, "mem_mhz": None, "how": None}
    df_lo = df_hi = None
    parts = devfreq.split(":")
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        df_lo, df_hi = int(parts[1]) // 1_000_000, int(parts[2]) // 1_000_000

    sm = measured.get("sm_mhz") if measured else None
    # Does devfreq describe the MEASURED GPU? Match on the reported clock rather than on the
    # device's name: on a two-GPU host devfreq belongs to the integrated part, and comparing the
    # frequency says so directly, where a name test ("is it a Thor?") is the kind of per-host
    # assumption that goes stale the moment a new platform arrives.
    if df_hi is not None and (sm is None or abs(sm - df_hi) <= 1):
        # min == max is a real lock: the governor has no range left to move within.
        clocks.update(sm_mhz=df_hi, how="devfreq", locked=(df_lo == df_hi))
    elif sm is not None:
        # No lock flag is queryable for discrete/SBSA parts, so our own service is the honest
        # authority for "locked" -- and it is named as such rather than implied.
        clocks.update(sm_mhz=sm, mem_mhz=measured.get("mem_mhz"),
                      how="service", locked=service_locked)

    gpu["_gpus"] = gpus
    gpu['_mps'] = mps_daemon
    gpu['_dist'] = distributed_built
    gpu['_clocks'] = clocks
    return graphics, gpu


def run_poller(host_id, alias, rdir, switch):
    """Blocking-ssh run-detection, on its own thread so the tail READER never stalls
    (previously the ssh ls/cat calls froze the chart ~0.5 s every few seconds)."""
    cur = None
    while True:
        # Removed from the lab? Then stop, before the PROFILES lookup below would raise.
        if host_removed(host_id):
            return
        # The WHOLE loop stands down during a quiet window, not just the GPU probe. `latest_run`
        # is an ssh carrying an `ls` and a `cat` -- the same class of 5 s burst, on the same
        # device, for run-detection nobody is waiting on while the driver is measuring a point it
        # launched itself.
        if is_quiet(host_id):
            time.sleep(1.0)
            continue
        newest, cfg = latest_run(alias, rdir, host_id)
        if newest and newest != cur:
            cur = newest
            switch["pending"] = (newest, cfg)  # picked up by the reader
        # HOST_PROBE IS THE EXPENSIVE HALF of this loop -- an ssh carrying nvidia-smi and a
        # handful of small reads, on the machine whose latency tail is the measurement. The
        # env switch exists to measure how much it actually costs (set it to 0 and re-run the
        # same experiment); it is not a supported operating mode, because without it the UI
        # loses GPU utilisation, the clock-lock state and the UNLOCKED flag that says a result
        # is not comparable.
        if GPU_POLL_ENABLED and not is_quiet(host_id):
            g, gpu = host_probe(alias, PROFILES[host_id].nvsmi_index)
        else:
            g, gpu = None, None
        # Cabling detection, once per host per time it comes up. NOT on a timer: a cable does not
        # move while nobody is at the bench, and this costs a container start. Doing it here rather
        # than behind a button is the point -- the warning it produces ("the bridge address
        # changed, so your camera channel is probably wrong") is only useful to somebody who is
        # NOT already thinking about cabling, and a button is only ever pressed by somebody who is.
        maybe_detect_source(host_id, alias, reachable=(g is not None))
        with _lock:
            state[host_id]["graphics"] = g
            gpu_clean = {k: v for k, v in (gpu or {}).items()
                         if k not in ("_mps", "_gpus", "_dist", "_clocks")}
            state[host_id]["gpu"] = gpu_clean
            state[host_id]["mps_daemon"] = (gpu or {}).get("_mps")
            state[host_id]["gpus"] = (gpu or {}).get("_gpus") or []
            state[host_id]["distributed_built"] = (gpu or {}).get("_dist")
            state[host_id]["clocks"] = (gpu or {}).get("_clocks") or {}
        time.sleep(5)


def read_run_file(alias, path, max_records=200000):
    """The whole of one finished run, read once, over one ssh.

    The other half of the quiet capture: with the live stream down for the duration of a
    benchmark point, this is how the samples are collected afterwards. One transfer of a file the
    app has already written costs the device a `cat` -- against a stream that ran for the entire
    measurement window.

    base64 because the payload is binary and an ssh pipe is not. A 3000-sample run is 192 KB, so
    the encoding overhead is irrelevant next to not having streamed it.

    Returns a list of raw record tuples, oldest first, or [] on any failure -- an unreadable file
    is reported by the caller as an aborted point, not raised.
    """
    rec = metrics_wire.RECORD.size
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", alias,
             f"tail -c {max_records * rec} {path} | base64 -w0"],
            capture_output=True, text=True, timeout=120)
    except (subprocess.SubprocessError, OSError):
        return []
    import base64
    try:
        raw = base64.b64decode((p.stdout or "").strip() or "")
    except Exception:  # noqa: BLE001 - a truncated transfer is a failed read, not a crash
        return []
    usable = len(raw) // rec * rec
    return [metrics_wire.RECORD.unpack_from(raw, i) for i in range(0, usable, rec)]


def run_file_path(alias, rdir, host_id):
    """Newest run file for a host, as an absolute path on the device."""
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", alias,
             f"ls -t {rdir}/run_*_host{host_id}.bin 2>/dev/null | head -1"],
            capture_output=True, text=True, timeout=25)
        return (p.stdout or "").strip()
    except (subprocess.SubprocessError, OSError):
        return ""


# Hosts whose worker threads are running. Not a list of who is IN the lab -- the registry is that,
# and it is the one that can change under us.
_WATCHED = set()
_watch_lock = threading.Lock()


def ensure_watched(host_id):
    """Start this host's workers unless something is already watching it. Idempotent.

    Returns True if this call started them, so a caller can say so.
    """
    with _watch_lock:
        if host_id in _WATCHED:
            return False
        _WATCHED.add(host_id)
    alias, rdir = HOSTS[host_id]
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
        for host_id in list(_WATCHED):
            if host_id not in PROFILES:
                _WATCHED.discard(host_id)


def host_worker(host_id, alias, rdir):
    """Reader: only reads the tail pipe (no ssh calls here), so it stays smooth."""
    switch = {"pending": None}
    threading.Thread(target=_supervised(run_poller, 'run_poller', host_id),
                     args=(host_id, alias, rdir, switch), daemon=True).start()
    threading.Thread(target=_supervised(ai_tail_worker, 'ai_tail', host_id),
                     args=(host_id, alias, rdir), daemon=True).start()
    tail = None
    buf = b""
    rec = metrics_wire.RECORD_SIZE
    while True:
        # Removed from the lab? Kill the tail on the way out. This is the thread that owns the
        # `ssh ... tail -f` for this host, and an orphaned one keeps streaming from the device
        # forever -- the exact leak _LIVE_TAILS exists to prevent at shutdown.
        if host_removed(host_id):
            if tail:
                tail.kill()
                _LIVE_TAILS.discard(tail)
            print(f"[host_worker] host {host_id} removed; worker stopping", flush=True)
            return
        pend = switch["pending"]
        if pend is not None:
            switch["pending"] = None
            newest, cfg = pend
            if tail:
                tail.kill()
                _LIVE_TAILS.discard(tail)
            buf = b""
            with _lock:
                st = state[host_id]
                st["compute"].clear()
                st["transport"].clear()
                st["prep"].clear()
                st["ai"].clear()
                st["ai_inline"] = False
                st["frames"].clear()
                st["run_id"] = cfg.get("run_id")
                st["config"] = cfg
            # A run file with a config sidecar means this machine has the source, a build, and
            # (on a bridge host) a converged clock. That is the definition of "set up", so retire
            # the empty-state here rather than waiting for someone to tick a box. Outside the
            # lock: it touches the registry file.
            platform_profile.mark_setup_complete(host_id)
            with _lock:
                st = state[host_id]
                st["run_max"] = 0.0
                st["run_max_transport"] = 0.0
                st["run_max_prep"] = 0.0
                st["run_max_ai"] = 0.0
                st["run_started_at"] = None
                st["last_frame"] = None
                st["gap_count"] = 0
                st["clock_anchor"] = None
                st["clock_last"] = None
                st["readout"].clear()
                st["xmit"].clear()
            # A wire-format mismatch does NOT fail loudly -- it silently misaligns every record
            # and produces plausible-looking nonsense (epoch timestamps read as latencies). So
            # check the version the app recorded before trusting a byte of it.
            wv = cfg.get("wire_version")
            if wv is not None and wv != metrics_wire.VERSION:
                print(f"[host {host_id}] SKIPPING run {cfg.get('run_id')}: it was written with "
                      f"wire version {wv}, this aggregator speaks {metrics_wire.VERSION}. "
                      f"Rebuild the app on the device (a stale binary is the usual cause).",
                      flush=True)
                with _lock:
                    state[host_id]["run_id"] = cfg.get("run_id")
                    state[host_id]["config"] = dict(cfg, wire_mismatch=True)
                tail = None
                continue
            tail = subprocess.Popen(
                ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5",
                 alias, f"tail -f -c +1 {newest}"],
                stdout=subprocess.PIPE,
            )
            _LIVE_TAILS.add(tail)
        # QUIET WINDOW: tear the stream down entirely rather than merely ignoring what it sends.
        # The cost is the ssh channel forwarding and encrypting records on the DEVICE, so reading
        # and discarding here would pay it in full for nothing.
        if is_quiet(host_id):
            if tail:
                _LIVE_TAILS.discard(tail)
                tail.kill()
                tail = None
                buf = b""
                cur = None      # force a fresh `latest_run` when the stream comes back
            time.sleep(0.3)
            continue
        if not tail:
            time.sleep(0.5)
            continue
        r, _, _ = select.select([tail.stdout], [], [], 0.3)
        if not r:
            continue
        chunk = os.read(tail.stdout.fileno(), 65536)
        if not chunk:
            time.sleep(0.2)
            continue
        buf += chunk
        n = len(buf) // rec
        if n:
            now = time.time()
            with _lock:
                st = state[host_id]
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
                for i in range(n):
                    _f, t0, t1, tf, t2, ai, _aux, tm = metrics_wire._RECORD.unpack_from(
                        buf, i * rec)
                    # Sensor frame indices are consecutive; a jump means frames the pipeline
                    # never processed -- i.e. the critical path could not keep up with the
                    # camera. Surfaced in the UI so an over-heavy kernel is obvious.
                    prev_f = st["last_frame"]
                    if prev_f is not None and _f > prev_f + 1:
                        st["gap_count"] += int(_f - prev_f - 1)
                    st["last_frame"] = _f
                    if warming:
                        continue  # discard this run's warmup/settling window entirely
                    # tf splits the host-side span into ingestion vs application compute. When
                    # tf is absent (0) the whole span stays attributed to compute, matching the
                    # pre-v2 meaning rather than fabricating a split.
                    have_tf = tf > 0
                    pr = tr = a = None
                    c = ((t2 - tf) if have_tf else (t2 - t1)) / 1e6  # milliseconds
                    st["compute"].append(c)
                    if have_tf:
                        pr = (tf - t1) / 1e6
                        st["prep"].append(pr)
                        if pr > st["run_max_prep"]:
                            st["run_max_prep"] = pr
                    if ai > 0:
                        st["ai_inline"] = True
                        a = ai / 1e6
                        st["ai"].append(a)
                        if a > st["run_max_ai"]:
                            st["run_max_ai"] = a
                    st["frames"].append(_f)
                    if c > st["run_max"]:
                        st["run_max"] = c
                    # Photon->host (t1-t0) only exists when the FPGA stamps t0 (HSB/RoCE path).
                    # The USB/V4L2 baseline (Spark) has no t0, so t0==0 -> series stays empty.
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
                    # tm shares t0's clock, so tm-t0 is a real elapsed time no matter how far the
                    # host has drifted. t1-tm is the one hop that crosses clocks -- and a NEGATIVE
                    # value there is not a fast transport, it is proof of clock skew.
                    if tm > 0 and t0 > 0:
                        st["readout"].append((tm - t0) / 1e6)
                        st["xmit"].append((t1 - tm) / 1e6)
                    if cap is not None:
                        cap.feed(_f, prev_f, c, pr, tr, a, now)
                st["last_rx"] = now
            buf = buf[n * rec :]


def clock_health(st):
    """How fast the host's clock is running relative to the sensor bridge's, in ppm.

    photon->memory subtracts an FPGA stamp from a host stamp, so it is only a latency if the two
    clocks agree. They are aligned once at startup and nothing keeps them aligned afterwards. The
    camera emits at a fixed rate, so between any two frames the FPGA advances by dt0 and the host
    by dt1; if the clocks ticked alike that ratio would be exactly 1, HOWEVER far apart they are
    set. So the ratio isolates the rate error from the offset.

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
        # How much of the CURRENT photon->memory reading is accumulated clock error rather than
        # latency, counting only from this run's start. The offset inherited from before the run
        # began is not knowable from here, so this is a floor, not the whole error.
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
        return {
            "status": "live" if live else "not-live",
            "run_id": st["run_id"],
            "run_started_at": started,
            "clocks": dict(st["clocks"] or {}),
            "source": metrics_wire.SOURCE_NAMES.get(cfg.get("source"), "?"),
            "gpu": metrics_wire.GPU_NAMES.get(cfg.get("gpu_target"), "?"),
            "graphics_enabled": st["graphics"],
        }


# Benchmark results land next to the run files, on the Mac: determinism-lab/results/benchmarks.
BENCH = bench.Bench(launch=lambda hid, act, cfg: launch(hid, act, cfg),
                    host_state=host_view,
                    # Quiet capture: the stream comes down for the length of a benchmark point and
                    # the samples are read from the run file afterwards. See _QUIET above.
                    quiet=(quiet_begin, quiet_end) if QUIET_CAPTURE else None,
                    # DETERMINISM_LAB_QUIET_CAPTURE=0 falls back to the streamed path, which is
                    # what the A/B that justifies this feature compares against. Not a tuning
                    # knob: the streamed path is measurably noisier on the device.
                    read_records=(lambda hid: read_run_file(
                        HOSTS[hid][0], run_file_path(HOSTS[hid][0], HOSTS[hid][1], hid))
                        if hid in HOSTS else []) if QUIET_CAPTURE else None,
                    # Resolved per export, not cached: the registry is the one place a device's
                    # name lives, and renaming one in Settings has to reach the CSV too.
                    host_name=lambda hid: getattr(platform_profile.profiles().get(hid), "name",
                                                  f"host {hid}"),
                    store_dir=Path(__file__).resolve().parents[2] / "results" / "benchmarks")


def snapshot():
    now = time.time()
    out = {"t": now, "hosts": {}}
    with _lock:
        for host_id, st in state.items():
            compute = list(st["compute"])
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

            transport = list(st["transport"])
            st_t = stats(transport)
            if st_t and st["run_max_transport"] > 0:
                st_t["max"] = round(st["run_max_transport"], 1)

            prep = list(st["prep"])
            st_p = stats(prep)
            if st_p and st["run_max_prep"] > 0:
                st_p["max"] = round(st["run_max_prep"], 1)

            ai_series = list(st["ai"])
            st_ai = stats(ai_series)
            if st_ai and st["run_max_ai"] > 0:
                st_ai["max"] = round(st["run_max_ai"], 1)

            # Fall back to the host's configured front-end only while no run has been seen
            # yet, so the row stays stable across offline/live instead of flickering.
            run_source = metrics_wire.SOURCE_NAMES.get(cfg.get("source"))
            if run_source is None:
                # No run seen yet: fall back to what the host is CONFIGURED for, so the row stays
                # stable across offline/live instead of flickering. The registry's `source` is the
                # cabling ("v4l2"/"sim"/"roce"); the wire's is the receiver that ran.
                configured = PROFILES[host_id].source
                run_source = {"v4l2": "usb", "sim": "sim"}.get(configured, "roce")
            # Photon->memory needs a stamp taken BEFORE the frame reached this host. The webcam has
            # none. The synthetic source does -- and uniquely, it takes that stamp from the SAME
            # clock as t1, so on that path the span is not merely available but drift-free.
            transport_available = run_source != "usb"

            out["hosts"][host_id] = {
                "status": status,
                "online": status == "live",  # kept for button enable/disable
                "source": metrics_wire.SOURCE_NAMES.get(cfg.get("source"), "?"),
                "gpu": metrics_wire.GPU_NAMES.get(cfg.get("gpu_target"), "?"),
                "camera_mode": cfg.get("camera_mode", 0),
                "show_camera": bool(cfg.get("show_camera", False)),
                "show_depth": bool(cfg.get("show_depth", False)),
                "distributed": st["distributed"],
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
                "mps": st["mps"],
                "mps_running": st.get("mps_daemon"),
                "knobs": knobs,
                "run_id": st["run_id"],
                "gaps": st["gap_count"],
                "graphics_enabled": st["graphics"],
                # The graphics poll doubles as a host liveness check: it returns None only when
                # the ssh itself failed, i.e. the host is unreachable (distinct from "reachable
                # but the measurement app is not running").
                "reachable": st["graphics"] is not None,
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
                "stats_compute": s,
                "stats_transport": st_t,
                "stats_prep": st_p,
                "stats_ai": st_ai,
                "chart_frames": list(st["frames"])[-CHART:],
                "chart_compute": [round(x, 3) for x in compute[-CHART:]],  # ms
                "chart_transport": [round(x, 3) for x in transport[-CHART:]],  # ms
                "chart_prep": [round(x, 3) for x in prep[-CHART:]],  # ms
                "chart_ai": [round(x, 3) for x in ai_series[-CHART:]],  # ms
                # photon->memory exists wherever the FPGA stamps t0 -- i.e. ANY HSB front-end
                # (RoCE, UDP sockets, CoE alike, since the stamp comes from the bridge and not
                # the transport) and never on the webcam path.
                #
                # Derived from the source the RUN actually reported, not from a static per-host
                # table. That table encodes "the Spark is a webcam machine", which stopped being
                # true the moment its image gained the RoCE front-end: once its ConnectX is
                # cabled it will report roce, and a hardcoded False would hide a measurement it
                # genuinely has. Same class of assumption as the hardcoded source/gpu_target
                # that made the Mini claim RoCE.
                "transport_available": transport_available,
                # What the bridge said about itself, detected once per time this host came up.
                # None while nothing has been asked yet; the UI shows that as "detecting".
                "bridge": st.get("bridge"),
                # The webcam equivalent: which node captures, and whether the configured mode is
                # one the camera actually offers.
                "camera": st.get("camera"),
                # Clock health, and the drift-free decomposition of photon->memory.
                "clock": clock_health(st),
                "stats_readout": stats(list(st["readout"])),   # tm-t0, FPGA clock only
                "stats_xmit": stats(list(st["xmit"])),         # t1-tm, crosses clocks
                # Frame preparation exists wherever the app stamps tf (any current build).
                "prep_available": True,
                # Available from either source: the in-process channel (single-process build)
                # or the AI process's own metrics file read over ssh (distributed build).
                "ai_available": True,
            }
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
    return control.launch(host_id, action, body, HOSTS, state, _lock)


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
