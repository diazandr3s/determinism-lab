"""Determinism Lab dashboard aggregator — runs ON THE MAC, pulls from devkits.

Connectivity: the Mac can SSH to every devkit, but devkits cannot route back over
the VPN. So the measurement app on each devkit writes a per-run metrics file
(run_<ts>_host<N>.bin, 40-byte records) + a .json sidecar; this aggregator finds
the newest run per host, reads its sidecar, and `ssh <host> tail -f`s the .bin.
When a newer run appears (a new app launch) it switches and clears the live window,
so runs never mix. All aggregation + rendering happen here on the Mac; the devkit
only appends to a file from a thread already off the isolated cores.

Run on the Mac:  python3 aggregator.py    then open http://localhost:8000
Zero dependencies (stdlib only).
"""

import argparse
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import bench
import metrics_wire

WINDOW = 2000
CHART = 600
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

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


def _ssh_probe(alias):
    """Ask a machine what GPU and board it is. Read-only, short timeout, never raises.

    Used by onboarding so an operator supplies an address and nothing else. A box that is off,
    unreachable or has no nvidia-smi returns a non-zero rc and an empty answer, which the caller
    reports as "unrecognised" rather than treating as an error -- an unknown platform is still a
    usable one, just with K3 off.
    """
    # Four facts, each on its own labelled line so a missing one is distinguishable from an empty
    # one. Order matches recognise()'s tiers: board SKU, product name, model, GPUs.
    #
    # /proc/device-tree/* is NUL-separated and NUL-terminated, hence the tr. It does not exist at
    # all on an ACPI-booted machine -- the DGX Spark has no device tree, which is exactly why DMI
    # is collected too rather than relying on the Tegra path alone.
    cmd = (
        "echo \"compatible=$(cat /proc/device-tree/compatible 2>/dev/null | tr '\\000' ',')\"; "
        "echo \"product=$(cat /sys/class/dmi/id/product_name 2>/dev/null)\"; "
        "echo \"model=$(cat /proc/device-tree/model 2>/dev/null | tr -d '\\000')\"; "
        "echo \"gpus=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null "
        "| paste -sd'|' -)\""
    )
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", alias, cmd],
            capture_output=True, text=True, timeout=20)
    except (subprocess.SubprocessError, OSError) as e:
        return 1, {"error": f"{type(e).__name__}: {e}"}
    fields = {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition("=")
        if k:
            fields[k.strip()] = v.strip()
    return p.returncode, fields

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


def _supervised(fn, name):
    """Run a worker thread so that a crash is LOUD.

    run_poller died on a NameError and took the GPU readout, graphics state and run detection
    with it -- silently, because a dead daemon thread looks exactly like an idle one. Anything
    long-lived gets wrapped so the failure is visible and the thread restarts.
    """
    def wrapper(*args, **kwargs):
        while True:
            try:
                fn(*args, **kwargs)
                return
            except Exception:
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
        newest, cfg = latest_run(alias, rdir, host_id)
        if newest and newest != cur:
            cur = newest
            switch["pending"] = (newest, cfg)  # picked up by the reader
        g, gpu = host_probe(alias, PROFILES[host_id].nvsmi_index)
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


def host_worker(host_id, alias, rdir):
    """Reader: only reads the tail pipe (no ssh calls here), so it stays smooth."""
    switch = {"pending": None}
    threading.Thread(target=_supervised(run_poller, 'run_poller'),
                     args=(host_id, alias, rdir, switch), daemon=True).start()
    threading.Thread(target=_supervised(ai_tail_worker, 'ai_tail'),
                     args=(host_id, alias, rdir), daemon=True).start()
    tail = None
    buf = b""
    rec = metrics_wire.RECORD_SIZE
    while True:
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
                run_source = "usb" if PROFILES[host_id].source == "v4l2" else "roce"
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


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ("/control", "/benchmark", "/hosts"):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.send_error(400)
            return
        if self.path == "/hosts":
            return self._hosts(body)
        host_id = int(body.get("host_id", 1))
        if self.path == "/benchmark":
            return self._benchmark(host_id, body)
        action = body.get("action", "")  # "start" | "restart" | "stop" | "graphics"

        # Graphics toggle: stop/start the desktop (gdm) on the measurement host. Xorg +
        # gnome-shell + any NoMachine session render on the SAME GPU we measure on, and their
        # bursts are the dominant cause of latency spikes -- so turning them off is a
        # first-class part of the demo, not a workaround. Takes effect immediately (no restart).
        if action == "graphics":
            if host_id not in HOSTS:
                self.send_error(400)
                return
            alias, _ = HOSTS[host_id]
            want_on = bool(body.get("enabled", True))
            cmd = ("sudo systemctl start gdm" if want_on else "sudo systemctl stop gdm")
            subprocess.Popen(["ssh", "-o", "BatchMode=yes", alias, cmd],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with _lock:
                state[host_id]["graphics"] = want_on  # optimistic; poller confirms within 5s
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if host_id not in HOSTS or action not in ("start", "restart", "stop"):
            self.send_error(400)
            return
        launch(host_id, action, body)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def _hosts(self, body):
        """Onboard / rename / remove a machine. The write side of the runtime registry.

        Only IDENTITY is settable here -- name, address, what is cabled to it. Platform character
        (SM geometry, the measured N-body floor, engine architecture) comes from FAMILIES, in git,
        because every value there has a reason attached and several were measured over hours. A UI
        that could overwrite them would strip the reasoning on the first save.
        """
        op = body.get("op", "")
        entries = platform_profile.load_registry()
        by_id = {e.host_id: e for e in entries}

        if op == "probe":
            # Ask the machine what it is, so the operator does not have to know our vocabulary.
            # Read-only and safe against a box that is off or unreachable: an unknown family is a
            # perfectly good answer, and the host is still usable with K3 disabled.
            alias = str(body.get("alias", ""))[:120]
            if not alias:
                return self._json({"ok": False, "error": "no address given"})
            rc, fields = _ssh_probe(alias)
            fam = platform_profile.recognise(fields) if rc == 0 else None
            return self._json({
                "ok": rc == 0, "reachable": rc == 0,
                # Everything the probe saw, so an operator can tell "unrecognised platform" from
                # "the box answered but has no GPU" without reading the server's log.
                "probe": fields,
                "family": fam,
                "families": [{"slug": s, "label": f.label}
                             for s, f in sorted(platform_profile.FAMILIES.items(),
                                                key=lambda kv: kv[1].label)],
            })

        if op == "add":
            alias = str(body.get("alias", ""))[:120]
            name = str(body.get("name", "") or alias)[:60]
            family = str(body.get("family", ""))[:60]
            if not alias:
                return self._json({"ok": False, "error": "no address given"})

            # FAMILY IS THE OPERATOR'S CALL, and "auto" is a legitimate one meaning "you work it
            # out". Naming a family explicitly is trusted -- someone who knows the box is a T5000
            # should not be blocked because it is powered off or its ssh key is not set up yet.
            #
            # An unrecognised platform is a normal outcome, not an error. It is onboarded as
            # unknown, which is honest: K3 off, conservative sizing, no engines. Better than
            # inheriting another platform's SM geometry on the strength of a shared word.
            probe = {}
            if family in ("", "auto", "unknown"):
                rc, probe = _ssh_probe(alias)
                family = (platform_profile.recognise(probe) or "") if rc == 0 else ""
            # Lowest free id. Host ids are small integers because they go into the wire record's
            # host_id byte and into run filenames; reusing a freed one is fine and keeps them
            # dense rather than climbing forever.
            host_id = next(i for i in range(1, 256) if i not in by_id)
            # Keep what the board called itself even when we recognised it: it is the display name
            # for a platform we do NOT know, and the tooltip's corroboration for one we do.
            reported = (probe.get("product") or probe.get("model") or "")[:120]
            entries.append(platform_profile.HostEntry(
                host_id=host_id, name=name, alias=alias, family=family,
                reported_product=reported,
                source=str(body.get("source", "roce"))[:16],
                hsb_ip=(str(body.get("hsb_ip", ""))[:64] or None),
                expander=(int(body["expander"]) if str(body.get("expander", "")).strip() != ""
                          else None)))
            platform_profile.save_registry(entries)
            with _lock:
                state[host_id]  # defaultdict: materialise the row so the UI can render it
            # The controls work immediately (they resolve the address live), but nothing is
            # TAILING the new host yet -- the per-host `ssh tail -f` workers are spawned once at
            # startup from --hosts. Say so rather than letting the operator wonder why a machine
            # they just added shows no data.
            return self._json({"ok": True, "host_id": host_id,
                               "family": family or None, "probe": probe,
                               "restart_required": True,
                               "note": "Added. Restart the aggregator with this host in --hosts "
                                       "to start streaming its metrics."})

        if op == "update":
            host_id = int(body.get("host_id", 0))
            e = by_id.get(host_id)
            if not e:
                return self._json({"ok": False, "error": f"no host {host_id}"})
            for k, cap in (("name", 60), ("alias", 120), ("family", 60), ("source", 16)):
                if k in body:
                    setattr(e, k, str(body[k])[:cap])
            platform_profile.save_registry(entries)
            return self._json({"ok": True})

        if op == "remove":
            host_id = int(body.get("host_id", 0))
            remaining = [e for e in entries if e.host_id != host_id]
            if len(remaining) == len(entries):
                return self._json({"ok": False, "error": f"no host {host_id}"})
            platform_profile.save_registry(remaining)
            with _lock:
                state.pop(host_id, None)
            return self._json({"ok": True})

        return self._json({"ok": False, "error": f"unknown op '{op}'"})

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _benchmark(self, host_id, body):
        """Registry + driver control. One endpoint, an `action` field, same shape as /control."""
        action = body.get("action", "")
        if host_id not in HOSTS:
            return self._json({"ok": False, "error": "unknown host"}, 400)
        if action == "register":
            # The stored config IS the /control request body. Storing the request rather than a
            # parsed summary is what makes a registered experiment replayable: there is no second
            # translation step that could drift from what the dashboard's own buttons send.
            exp = BENCH.register(host_id, body.get("config") or {}, body.get("label", ""),
                                 body.get("repeats", 1), body.get("samples", 0))
            return self._json({"ok": True, "experiment": exp})
        if action == "unregister":
            BENCH.unregister(host_id, int(body.get("id", 0)))
            return self._json({"ok": True})
        if action == "clear_queue":
            BENCH.clear_queue(host_id)
            return self._json({"ok": True})
        if action == "clear_results":
            BENCH.clear_results(host_id)
            return self._json({"ok": True})
        if action == "run":
            ok, err = BENCH.start(host_id)
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
        if action == "stop":
            BENCH.stop()
            return self._json({"ok": True})
        return self._json({"ok": False, "error": "unknown action"}, 400)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._serve_page()
        if self.path == "/stream":
            return self._serve_stream()
        if self.path.startswith("/benchmark/export"):
            return self._serve_export()
        self.send_error(404)

    def _serve_export(self):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        host_id = int(q["host_id"][0]) if q.get("host_id") else None
        if (q.get("fmt") or ["csv"])[0] == "json":
            body = json.dumps([r for r in BENCH.results
                               if host_id is None or r["host_id"] == host_id],
                              indent=1).encode()
            ctype, ext = "application/json", "json"
        else:
            body = BENCH.csv(host_id).encode()
            ctype, ext = "text/csv", "csv"
        name = f"determinism-lab-benchmark{'-host' + str(host_id) if host_id else ''}.{ext}"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_page(self):
        body = (WEB_DIR / "index.html").read_bytes()
        # Stamp the page's own mtime + size into it so the running build is visible in the UI.
        # Without this there is no way to tell a stale cached page from a current one, which has
        # already cost a debugging session: the served file was correct while the browser was
        # executing an older copy.
        stamp = time.strftime("%H:%M:%S",
                              time.localtime((WEB_DIR / "index.html").stat().st_mtime))
        body = body.replace(b"__BUILD_STAMP__", f"{stamp}·{len(body) // 1024}k".encode())
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        # This file changes constantly during development and the browser has no way to know.
        # Never cache it.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            while True:
                self.wfile.write(f"data: {json.dumps(snapshot())}\n\n".encode())
                self.wfile.flush()
                time.sleep(1 / 15)
        except (BrokenPipeError, ConnectionResetError):
            pass


def launch(host_id, action, body):
    """Start / restart / stop the measurement app on a host with a given configuration.

    Shared by the /control endpoint and the benchmark driver, deliberately: a benchmark point has
    to be launched by EXACTLY the same path a hand-driven run uses, or the table would be
    describing a configuration the dashboard cannot reproduce. `body` is the same dict the UI
    posts, which is also what a registered experiment stores -- so replaying an experiment is
    replaying a request.
    """
    alias, rdir = HOSTS[host_id]
    load = bool(body.get("load", False))
    show_camera = bool(body.get("show_camera", False))
    show_depth = bool(body.get("show_depth", False))
    if show_depth:
        load = True  # depth map comes from the Depth Anything branch
    script = rdir.rsplit("/", 1)[0] + "/scripts/run_app.sh"  # ~/determinism-lab/scripts/...
    gpu = 1 if body.get("gpu") == "igpu" else 0
    # so skip the ~30-40s FPGA reset + PTP re-convergence. A cold "start" does the full reset.
    skip_reset = "1" if action == "restart" else ""
    # Determinism knobs -> run_app KNOBS -> --knobs. Sanitize to the known knob tokens (this
    # string is interpolated into the ssh command, so never forward raw client input).
    knobs = ",".join(k for k in str(body.get("knobs", "")).split(",")
                     if k in ("k1", "k2", "k3", "k4"))
    # Critical kernel selection + its tuning dial.
    kernel = str(body.get("kernel", "roi"))
    if kernel not in ("off", "roi", "nbody"):
        kernel = "roi"
    try:
        bodies = max(4096, min(524288, int(body.get("bodies", 65536))))
    except (TypeError, ValueError):
        bodies = 65536
    # AI input resolution: the antagonist's intensity dial (multiple of 14, one dynamic
    # DA3 engine covers the range).
    try:
        ai_size = int(body.get("ai_size", 714))
    except (TypeError, ValueError):
        ai_size = 714
    if ai_size % 14 or not (98 <= ai_size <= 1400):
        ai_size = 714
    # Topology: 1 = the critical_path_distributed two-process build (critical + ai joined by UCXX),
    # empty = the single-process critical_path build. Coerced to a literal so nothing
    # from the client reaches the ssh command line.
    distributed = "1" if body.get("distributed") else ""
    # MPS is host-level state (like gdm) but restart-gated, because clients bind to the MPS
    # server when their CUDA context is created -- the daemon must be up before the app starts.
    mps = "1" if body.get("mps") else ""
    profile = PROFILES.get(host_id)
    hsb_env = ""
    if profile and profile.hsb_ip is not None:
        hsb_env = f" HOLOLINK_IP={profile.hsb_ip} EXPANDER={profile.expander}"
    # Model choice, coerced to a known value so nothing from the client reaches the ssh
    # command line. Falls back to the default rather than erroring: an unknown model should
    # start something sensible, not refuse to run.
    ai_model = str(body.get("ai_model", "") or DEFAULT_AI_MODEL)
    if ai_model not in AI_MODELS:
        ai_model = DEFAULT_AI_MODEL
    engine_env = ""
    engines = profile.engines if profile else {}
    if engines:
        engine_env = f" ENGINE={engines.get(ai_model, engines[DEFAULT_AI_MODEL])}"
    source = profile.source if profile else "roce"
    env = (f"SOURCE={source} HOST_ID={host_id} GPU={gpu} "
           f"SKIP_RESET={skip_reset} KNOBS={knobs} KERNEL={kernel} BODIES={bodies} "
           f"AI_SIZE={ai_size} DISTRIBUTED={distributed} MPS={mps}") + hsb_env + engine_env
    # Green-context split: the UI slider wins when it sends one, otherwise fall back to the
    # per-host default. Clamped server-side too -- an unrealizable split does not fail
    # politely, it dies at graph activation.
    split = greenctx_split(host_id)
    if split:
        crit_sms, load_sms = split
        total = crit_sms + load_sms
        if kernel == "nbody" and profile.nbody_critical_sms:
            crit_sms, load_sms = greenctx_split(host_id, profile.nbody_critical_sms)
        try:
            req = int(body.get("critical_sms") or 0)
        except (TypeError, ValueError):
            req = 0
        if 0 < req < total:
            crit_sms, load_sms = req, total - req
        env += f" CRITICAL_SMS={crit_sms} LOAD_SMS={load_sms}"
    with _lock:
        state[host_id]["starting_requested_at"] = 0.0 if action == "stop" else time.time()
        if action != "stop":
            state[host_id]["distributed"] = bool(distributed)
            state[host_id]["mps"] = bool(mps)
            state[host_id]["ai_model"] = ai_model
    if action == "stop":
        cmd = f"{env} bash {script} stop"
    else:
        flags = " ".join(f for f, on in [("--load", load), ("--show-camera", show_camera),
                                         ("--show-depth", show_depth)] if on)
        cmd = f"{env} bash {script} start {flags}"
    # fire-and-forget; the dashboard will pick up the new run file automatically
    subprocess.Popen(["ssh", "-o", "BatchMode=yes", alias, cmd],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-port", type=int, default=8000)
    # WHICH MACHINES: the registry, unless you say otherwise.
    #
    # This used to default to "1,2,3" -- three ids hardcoded on a command line, which meant the
    # lab's membership lived in whatever someone last typed. Now env/registry.json is the
    # persistent answer to "what is in this lab", so it is also the answer here. Onboarding a
    # machine from Settings and restarting is enough; nobody has to remember to widen a flag.
    #
    # --hosts survives as a FILTER, for watching a subset without removing the rest -- useful when
    # one box is being rebuilt, or when you deliberately want one bridge host at a time.
    ap.add_argument("--hosts", default="",
                    help="comma host_ids to pull (default: every host in the registry)")
    args = ap.parse_args()
    registry_ids = sorted(platform_profile.profiles())
    if args.hosts.strip():
        wanted = [int(x) for x in args.hosts.split(",") if x.strip()]
        unknown = [h for h in wanted if h not in registry_ids]
        if unknown:
            print(f"[aggregator] --hosts names {unknown}, which are not in the registry "
                  f"({platform_profile.REGISTRY_PATH}). Known: {registry_ids}")
            return
    else:
        wanted = registry_ids
    if not wanted:
        print(f"[aggregator] no hosts in {platform_profile.REGISTRY_PATH}. "
              f"Start it anyway and add one from Settings, or delete that file to re-seed.")
    for hid in wanted:
        alias, rdir = HOSTS[hid]
        threading.Thread(target=host_worker, args=(hid, alias, rdir), daemon=True).start()
    named = ", ".join(f"{h}:{platform_profile.profiles()[h].name}" for h in wanted)
    print(f"[aggregator] pulling {named or '(none)'} via ssh tail"
          f"{'' if args.hosts.strip() else ' (all hosts in the registry)'}")
    print(f"[aggregator] open http://localhost:{args.http_port}")
    ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler).serve_forever()


if __name__ == "__main__":
    atexit.register(_reap_tails)
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, lambda *_a: (_reap_tails(), sys.exit(0)))
    main()
