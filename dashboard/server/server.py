"""The Determinism Lab dashboard: HTTP, SSE, and the routes the browser talks to.

Run on your laptop:  python3 server.py     then open http://localhost:8000
Stdlib only -- no pip, no virtualenv, no node.

WHAT IS HERE AND WHAT IS NOT
----------------------------
This file serves. It owns the routes, the event stream and the page, and nothing else:

    collector.py   pulls from devices over SSH, decodes the wire records, keeps the windows
                   and computes the statistics. ~800 lines, and the substantial half.
    control.py     acts ON devices: start/stop the app, probe what a box is.
    platform_profile.py  who is in the lab (registry) and what each platform IS (families).
    bench.py       the experiment queue and the benchmark driver.

Those were all one 1200-line file called aggregator.py. Splitting it was worth doing for a
reason beyond tidiness: they have different failure modes. A collector fault loses a chart; a
control fault leaves a camera held open or an app running that nobody meant to start; a server
fault is a blank page. Keeping them apart makes it obvious which one you are looking at.

The routes:

    GET  /                    the single-file UI
    GET  /stream              server-sent events, one snapshot at 15 Hz
    GET  /benchmark/export    CSV or JSON of benchmark results
    POST /control             start / restart / stop the app, toggle the desktop
    POST /benchmark           register, run and clear experiments
    POST /hosts               the device registry: probe, add, rename, remove
"""

import argparse
import json
import re
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import collector
import control
import platform_profile
# Imported by name so the handler body reads the way it did when this was one file. These are
# collector's singletons -- the live host table, the shared lock, the per-host state, the
# benchmark driver -- and the server only reads them.
from collector import BENCH, HOSTS, WEB_DIR, _lock, launch, snapshot, state


def _looks_like_ipv4(s):
    """Four dotted octets, each 0-255. Not a general address parser -- just enough that nothing
    from a browser reaches an ssh command line unless it is unmistakably an address."""
    parts = s.split(".")
    return len(parts) == 4 and all(p.isdigit() and len(p) <= 3 and 0 <= int(p) <= 255
                                   for p in parts)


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
            families = [{"slug": s, "label": f.label}
                        for s, f in sorted(platform_profile.FAMILIES.items(),
                                           key=lambda kv: kv[1].label)]
            if not alias:
                # No address: the caller just wants the family list, which is what the Settings
                # dropdown needs before anyone has typed anything.
                return self._json({"ok": True, "reachable": None, "probe": {},
                                   "family": None, "families": families})
            rc, fields = control.ssh_probe(alias)
            fam = platform_profile.recognise(fields) if rc == 0 else None
            return self._json({
                "ok": rc == 0, "reachable": rc == 0,
                # Everything the probe saw, so an operator can tell "unrecognised platform" from
                # "the box answered but has no GPU" without reading the server's log.
                "probe": fields,
                "family": fam,
                "families": families,
            })

        if op == "add":
            alias = str(body.get("alias", ""))[:120]
            name = str(body.get("name", "") or alias)[:60]
            family = str(body.get("family", ""))[:60]
            if not alias:
                return self._json({"ok": False, "error": "no address given"})

            # ALREADY IN THE LAB? Compare RESOLVED addresses, not the strings that were typed.
            # "mini" and "10.21.11.143" are the same machine, and the registry stores whichever
            # one the operator happened to use first.
            #
            # This is not a tidiness rule. Registering one machine twice gives it two host_ids,
            # and host_id is what run filenames and the wire record's own field are keyed on --
            # so both entries tail the SAME run file, each believing it owns it, and the two tabs
            # show the same numbers under different names. The failure that produced this check
            # was quieter still: an address was mistyped as another bench machine's, the probe
            # dutifully reported what it found there, and the new tab was labelled with the right
            # platform for the wrong box.
            new_addr = control.resolve_address(alias)
            if new_addr:
                for e in entries:
                    if control.resolve_address(e.alias) == new_addr:
                        return self._json({
                            "ok": False,
                            "error": f"{new_addr} is already host {e.host_id} "
                                     f'("{e.name}", registered as "{e.alias}"). '
                                     f"Rename or remove that one first."})

            # FAMILY IS THE OPERATOR'S CALL, and "auto" is a legitimate one meaning "you work it
            # out". Naming a family explicitly is trusted -- someone who knows the box is a T5000
            # should not be blocked because it is powered off or its ssh key is not set up yet.
            #
            # An unrecognised platform is a normal outcome, not an error. It is onboarded as
            # unknown, which is honest: K3 off, conservative sizing, no engines. Better than
            # inheriting another platform's SM geometry on the strength of a shared word.
            probe = {}
            if family in ("", "auto", "unknown"):
                rc, probe = control.ssh_probe(alias)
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
            # START ITS WORKERS NOW rather than at the next reconcile, so the device is being
            # probed by the time the drawer has finished repainting. `reachable` comes from a poll
            # only a worker performs, so without this the machine reads "unreachable" -- however
            # reachable it is -- until something starts watching it.
            #
            # collector.watch_registry would pick it up within seconds anyway; this is the same
            # call, made immediately. Both go through ensure_watched, so a race between them
            # cannot produce two sets of workers for one host.
            collector.ensure_watched(host_id)
            return self._json({"ok": True, "host_id": host_id,
                               "family": family or None, "probe": probe,
                               "restart_required": False,
                               "note": "Added, and being watched now. Set it up with agents."})

        if op == "update":
            host_id = int(body.get("host_id", 0))
            e = by_id.get(host_id)
            if not e:
                return self._json({"ok": False, "error": f"no host {host_id}"})
            for k, cap in (("name", 60), ("alias", 120), ("family", 60)):
                if k in body:
                    setattr(e, k, str(body[k])[:cap])
            # CABLING, not identity. These three decide what the launcher does, so they are
            # validated against the values the apps actually implement rather than truncated: a
            # typo would reach run_app.sh as SOURCE=<garbage> and fall through to the sensor-bridge
            # branch, i.e. a host with no bridge would try to bring one up.
            # Changing the front-end deliberately does NOT re-arm detection. Flipping the dropdown
            # is not a cabling event, and re-probing on every flip means a container start each
            # time somebody looks around the UI. The cached answer is kept and simply not shown
            # while the host is on another front-end; switching back displays it immediately.
            #
            # What DOES re-arm it is the host going away and coming back, which is when a cable is
            # actually likely to have moved -- see collector.maybe_detect_bridge.
            if "source" in body and str(body["source"]) in ("roce", "v4l2", "sim"):
                e.source = str(body["source"])
            if "hsb_ip" in body:
                ip = str(body["hsb_ip"]).strip()[:45]
                # Dotted quad or nothing. This is interpolated into an ssh command line by
                # control.launch, so it is coerced to a literal rather than forwarded.
                if ip == "" or _looks_like_ipv4(ip):
                    e.hsb_ip = ip or None
                else:
                    return self._json({"ok": False, "error": f"'{ip}' is not an IPv4 address"})
            for k, pat in (("video_device", r"/dev/video\d+"), ("video_format", r"[A-Za-z0-9]{1,4}")):
                if k in body and re.fullmatch(pat, str(body[k])):
                    setattr(e, k, str(body[k]))
            for k, lo, hi in (("video_width", 32, 7680), ("video_height", 32, 4320),
                              ("video_fps", 1, 480)):
                if k in body:
                    try:
                        setattr(e, k, max(lo, min(hi, int(body[k]))))
                    except (TypeError, ValueError):
                        pass
            if "sim_transport" in body and str(body["sim_transport"]) in (
                    "memory", "pcie", "udp", "tcp"):
                e.sim_transport = str(body["sim_transport"])
            # The bridge's ingest, saved like the synthetic one beside it. Same validation shape:
            # an unrecognised value is IGNORED rather than stored, because this reaches run_app.sh
            # as TRANSPORT=<value> and a typo there is a failed launch.
            if "hsb_transport" in body and str(body["hsb_transport"]) in (
                    "auto", "roce", "sockets", "coe"):
                e.hsb_transport = str(body["hsb_transport"])
            # sim_chunk's floor is 0, not 1: zero means "the whole frame in one piece", which is a
            # real choice rather than an unset value. The ceiling is the UDP datagram limit.
            # Sensor image controls. digital gain has no "unset" -- 0 is the sensor floor and a
            # legitimate choice -- while exposure and analog gain use -1 for "keep the mode
            # default", so their floor is -1 rather than 0.
            for k, lo, hi in (("hsb_digital_gain", 0, 255), ("hsb_exposure", -1, 65535),
                              ("hsb_analog_gain", -1, 65535)):
                if k in body:
                    try:
                        setattr(e, k, max(lo, min(hi, int(body[k]))))
                    except (TypeError, ValueError):
                        pass
            for k, lo, hi in (("sim_width", 64, 16384), ("sim_height", 64, 16384),
                              ("sim_bytes", 0, 268435456), ("sim_fps", 1, 1000),
                              ("sim_chunk", 0, 65507)):
                if k in body:
                    try:
                        setattr(e, k, max(lo, min(hi, int(body[k]))))
                    except (TypeError, ValueError):
                        pass
            if "expander" in body:
                try:
                    e.expander = max(0, min(7, int(body["expander"])))
                except (TypeError, ValueError):
                    pass   # leave the stored value; a bad number is not a reason to lose a good one
            platform_profile.save_registry(entries)
            p = platform_profile.PROFILES.get(host_id)
            return self._json({"ok": True, "profile": p.ui_dict() if p else None})

        if op == "probe_camera":
            # The webcam twin of probe_bridge, delegating to the same detection the automatic path
            # runs so the hand-pressed button cannot answer differently from the automatic one.
            host_id = int(body.get("host_id", 0))
            e = by_id.get(host_id)
            if not e:
                return self._json({"ok": False, "error": f"no host {host_id}"})
            collector.detect_camera(host_id, e.alias, persist=False)
            with _lock:
                c = dict(state[host_id].get("camera") or {})
            p = platform_profile.PROFILES.get(host_id)
            return self._json({"ok": c.get("status") == "ok", "camera": c,
                               "profile": p.ui_dict() if p else None})

        if op == "probe_bridge":
            # Ask the machine what sensor bridge is actually cabled to it, and whether that bridge
            # is taking its clock from this host. Both are things the host knows and nobody should
            # have to type -- and the second one took a physical re-cable and two rounds of manual
            # tcpdump to establish the first time.
            host_id = int(body.get("host_id", 0))
            e = by_id.get(host_id)
            if not e:
                return self._json({"ok": False, "error": f"no host {host_id}"})
            # Delegates to the SAME function the automatic detection uses, rather than repeating
            # the reconcile-with-the-registry rules here. Two implementations of "what do we do
            # with the answer" would drift, and the pressed-by-hand path is the one people would
            # trust when they disagreed.
            collector.detect_bridge(host_id, e.alias, persist=False)
            with _lock:
                b = dict(state[host_id].get("bridge") or {})
            p = platform_profile.PROFILES.get(host_id)
            return self._json({
                "ok": b.get("status") == "ok", "bridge": b,
                "probe": {"bridge_ip": b.get("ip"), "sensor_number": b.get("sensor_number")},
                "moved": b.get("moved"), "previous_ip": b.get("previous_ip"),
                "profile": p.ui_dict() if p else None,
            })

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

    def _benchmark(self, host_id, body):
        """Registry + driver control. One endpoint, an `action` field, same shape as /control."""
        action = body.get("action", "")
        # Whole-lab actions come first, because they are not addressed to a host. The Experiments
        # page drives every device at once, so it has no host_id to send -- rejecting these on the
        # host check below would 400 the only button on that page.
        if action == "run_all":
            # `exp_ids` present -> Start Selected. Absent -> Start All. Deliberately one route
            # rather than two: the driver, the refusals and the progress state are identical, and
            # the only difference is which points get expanded.
            ids = body.get("exp_ids")
            ok, err = BENCH.start(sorted(HOSTS), ids if isinstance(ids, list) else None)
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
        if action == "stop":
            BENCH.stop()
            return self._json({"ok": True})
        if action == "clear_results_all":
            BENCH.clear_results()
            return self._json({"ok": True})
        if host_id not in HOSTS:
            return self._json({"ok": False, "error": "unknown host"}, 400)
        if action == "register":
            # The stored config IS the /control request body. Storing the request rather than a
            # parsed summary is what makes a registered experiment replayable: there is no second
            # translation step that could drift from what the dashboard's own buttons send.
            exp = BENCH.register(host_id, body.get("config") or {}, body.get("label", ""),
                                 body.get("repeats", 1), body.get("samples", 0))
            return self._json({"ok": True, "experiment": exp})
        if action == "update_exp":
            ok, err = BENCH.update(host_id, int(body.get("id", 0)),
                                   label=body.get("label"), repeats=body.get("repeats"),
                                   samples=body.get("samples"))
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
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
            ok, err = BENCH.start([host_id])
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
        return self._json({"ok": False, "error": "unknown action"}, 400)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._serve_page()
        if self.path == "/stream":
            return self._serve_stream()
        if self.path.startswith("/benchmark/export"):
            return self._serve_export()
        if self.path.startswith("/logs"):
            return self._serve_logs()
        if self.path.startswith("/js/") or self.path.startswith("/css/"):
            return self._serve_static(self.path)
        self.send_error(404)

    def _serve_static(self, path):
        """The page's own JS and CSS. Two directories, two extensions, nothing else.

        `index.html` was 3200 lines because everything lived in it. Splitting it needed no build
        step -- classic <script> tags share one global scope, so it is a pure move -- but it does
        need the server to hand over more than one file.

        The path is resolved and then checked to be INSIDE web/, so a request for
        /js/../../../etc/passwd resolves out of the tree and is refused. This server binds to
        127.0.0.1, but "only I can reach it" is not a reason to serve arbitrary files.
        """
        rel = path.lstrip("/").split("?", 1)[0]
        target = (WEB_DIR / rel).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve()) + "/") or not target.is_file():
            self.send_error(404)
            return
        ctype = "application/javascript" if target.suffix == ".js" else "text/css"
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        # Same no-cache rule as the page: these change constantly during development and a browser
        # executing yesterday's copy of one file while the rest are current is the worst of both.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_logs(self):
        """The app's journal on one device, on demand.

        GET, not part of /stream, and deliberately not polled: the stream carries every host on
        every tick, and putting a journal read in it would mean an ssh round trip per host per
        tick -- more load on the machine than the thing being measured. The UI asks for this when
        someone opens the Logs section or presses Refresh.
        """
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            host_id = int(q.get("host_id", ["0"])[0])
            lines = int(q.get("lines", ["300"])[0])
        except ValueError:
            return self._json({"ok": False, "error": "bad host_id or lines"}, 400)
        host = HOSTS.get(host_id)
        if not host:
            return self._json({"ok": False, "error": f"unknown host {host_id}"}, 400)
        # REFUSED WHILE THE BENCHMARK DRIVER IS CAPTURING, at the server rather than only in the
        # browser. The UI already greys the button, but the rule protects the numbers and a rule
        # that only exists in the client is one page-reload away from not existing -- and this is
        # reachable by anyone who types the URL.
        #
        # Reading the log is cheap now (a tail, not a journalctl), but "cheap" is not "free": it is
        # still an sshd fork on a host that is supposed to be running the app and nothing else, and
        # a benchmark point is 2000 samples whose p99 and max are the output.
        if BENCH.run and BENCH.run.get("active"):
            return self._json({"ok": False, "error":
                               "a benchmark is capturing — the log is not read while measuring. "
                               "Stop the run, or wait for it to finish."}, 409)
        return self._json({"ok": True, "text": control.ssh_logs(host[0], lines, host_id)})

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-port", type=int, default=8000)
    # WHICH MACHINES: the registry, unless you say otherwise.
    #
    # This used to default to "1,2,3" -- three ids hardcoded on a command line, which meant the
    # lab's membership lived in whatever someone last typed. Now dashboard/registry.json is the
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
            print(f"[dashboard] --hosts names {unknown}, which are not in the registry "
                  f"({platform_profile.REGISTRY_PATH}). Known: {registry_ids}")
            return
    else:
        wanted = registry_ids
    if not wanted:
        print(f"[dashboard] no hosts in {platform_profile.REGISTRY_PATH}. "
              f"Start it anyway and add one from Settings, or delete that file to re-seed.")
    # Watch whoever is in the registry, and KEEP watching whoever is in the registry. This used to
    # be a one-shot loop over `wanted`, which made "is this machine watched?" depend on how it was
    # registered rather than on whether it is: a host added by a dashboard running older code, or
    # written into the registry by hand, was never picked up, and since `reachable` comes from a
    # poll only a worker performs, it read "unreachable" indefinitely with nothing to say why.
    only = set(wanted) if args.hosts.strip() else None
    for hid in wanted:
        collector.ensure_watched(hid)
    threading.Thread(target=collector.watch_registry, args=(only,), daemon=True).start()
    named = ", ".join(f"{h}:{platform_profile.profiles()[h].name}" for h in wanted)
    print(f"[dashboard] pulling {named or '(none)'} via ssh tail"
          f"{'' if args.hosts.strip() else ' (all hosts in the registry)'}")
    print(f"[dashboard] open http://localhost:{args.http_port}")
    ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler).serve_forever()


if __name__ == "__main__":
    # The tails belong to the collector but must be reaped by whoever owns the process, which is
    # this one. Killing the dashboard without this orphans an ssh per host and they keep
    # streaming from the devkits forever.
    collector.install_tail_reaping()
    main()
