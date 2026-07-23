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
import subprocess
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import metrics_wire

WINDOW = 2000
CHART = 600
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# host_id -> (ssh alias, remote results dir)
HOSTS = {
    1: ("t7000", "~/determinism-lab/results"),
    2: ("mini", "~/determinism-lab/results"),
    3: ("spark", "~/determinism-lab/results"),
}

_lock = threading.Lock()
DISCARD_SECONDS = 3.0  # discard each run's first seconds (frame-1 CUDA/TRT/Holoviz warmup,
#                        GPU clock ramp, settling). Steady-state by ~1s; 3s = margin. Tunable.
START_GRACE = 60.0  # after a start/restart request, show "starting" until data flows

state = defaultdict(
    lambda: {
        "compute": deque(maxlen=WINDOW),
        "frames": deque(maxlen=WINDOW),
        "run_id": None,
        "config": {},
        "last_rx": 0.0,
        "run_max": 0.0,  # historical worst-case THIS run (post-warmup)
        "run_started_at": None,  # wall time of this run's first record
        "starting_requested_at": 0.0,  # wall time a start/restart was requested
    }
)


def stats(vals):
    if not vals:
        return {}
    s = sorted(vals)
    n = len(s)
    mean = sum(s) / n
    var = sum((x - mean) ** 2 for x in s) / n
    q = lambda p: s[min(n - 1, int(p * (n - 1) + 0.5))]
    # values are milliseconds; 2 decimals keeps sub-ms differences visible
    return {
        "n": n, "min": round(s[0], 2), "mean": round(mean, 2), "p50": round(q(0.50), 2),
        "p99": round(q(0.99), 2), "max": round(s[-1], 2), "std": round(var ** 0.5, 2),
    }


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


def run_poller(host_id, alias, rdir, switch):
    """Blocking-ssh run-detection, on its own thread so the tail READER never stalls
    (previously the ssh ls/cat calls froze the chart ~0.5 s every few seconds)."""
    cur = None
    while True:
        newest, cfg = latest_run(alias, rdir, host_id)
        if newest and newest != cur:
            cur = newest
            switch["pending"] = (newest, cfg)  # picked up by the reader
        time.sleep(5)


def host_worker(host_id, alias, rdir):
    """Reader: only reads the tail pipe (no ssh calls here), so it stays smooth."""
    switch = {"pending": None}
    threading.Thread(target=run_poller, args=(host_id, alias, rdir, switch), daemon=True).start()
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
            buf = b""
            with _lock:
                st = state[host_id]
                st["compute"].clear()
                st["frames"].clear()
                st["run_id"] = cfg.get("run_id")
                st["config"] = cfg
                st["run_max"] = 0.0
                st["run_started_at"] = None
            tail = subprocess.Popen(
                ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5",
                 alias, f"tail -f -c +1 {newest}"],
                stdout=subprocess.PIPE,
            )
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
                for i in range(n):
                    _f, t0, t1, t2, _aux = metrics_wire._RECORD.unpack_from(buf, i * rec)
                    if warming:
                        continue  # discard this run's warmup/settling window entirely
                    c = (t2 - t1) / 1e6  # milliseconds
                    st["compute"].append(c)
                    st["frames"].append(_f)
                    if c > st["run_max"]:
                        st["run_max"] = c
                st["last_rx"] = now
            buf = buf[n * rec :]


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

            out["hosts"][host_id] = {
                "status": status,
                "online": status == "live",  # kept for button enable/disable
                "source": metrics_wire.SOURCE_NAMES.get(cfg.get("source"), "?"),
                "gpu": metrics_wire.GPU_NAMES.get(cfg.get("gpu_target"), "?"),
                "camera_mode": cfg.get("camera_mode", 0),
                "show_camera": bool(cfg.get("show_camera", False)),
                "show_depth": bool(cfg.get("show_depth", False)),
                "knobs": knobs,
                "run_id": st["run_id"],
                "gaps": 0,
                "stats": s,
                "chart_frames": list(st["frames"])[-CHART:],
                "chart_compute": [round(x, 3) for x in compute[-CHART:]],  # ms
            }
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        if self.path != "/control":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.send_error(400)
            return
        host_id = int(body.get("host_id", 1))
        action = body.get("action", "")  # "start" | "restart" | "stop"
        load = bool(body.get("load", False))
        show_camera = bool(body.get("show_camera", False))
        show_depth = bool(body.get("show_depth", False))
        if show_depth:
            load = True  # depth map comes from the Depth Anything branch
        if host_id not in HOSTS or action not in ("start", "restart", "stop"):
            self.send_error(400)
            return
        alias, rdir = HOSTS[host_id]
        script = rdir.rsplit("/", 1)[0] + "/scripts/run_app.sh"  # ~/determinism-lab/scripts/...
        gpu = 1 if body.get("gpu") == "igpu" else 0
        with _lock:
            state[host_id]["starting_requested_at"] = 0.0 if action == "stop" else time.time()
        if action == "stop":
            cmd = f"HOST_ID={host_id} GPU={gpu} bash {script} stop"
        else:
            flags = " ".join(f for f, on in [("--load", load), ("--show-camera", show_camera),
                                             ("--show-depth", show_depth)] if on)
            cmd = f"HOST_ID={host_id} GPU={gpu} bash {script} start {flags}"
        # fire-and-forget; the dashboard will pick up the new run file automatically
        subprocess.Popen(["ssh", "-o", "BatchMode=yes", alias, cmd],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = (WEB_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/stream":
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
        else:
            self.send_error(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-port", type=int, default=8000)
    ap.add_argument("--hosts", default="1,2,3", help="comma host_ids to pull")
    args = ap.parse_args()
    for hid in [int(x) for x in args.hosts.split(",") if x.strip()]:
        alias, rdir = HOSTS[hid]
        threading.Thread(target=host_worker, args=(hid, alias, rdir), daemon=True).start()
    print(f"[aggregator] pulling hosts {args.hosts} via ssh tail")
    print(f"[aggregator] open http://localhost:{args.http_port}")
    ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler).serve_forever()


if __name__ == "__main__":
    main()
