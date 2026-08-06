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
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import collector
import control
import descriptor_catalog
import platform_profile
from labctl.request_schema import (
    BENCHMARK_DEFAULT_SAMPLES,
    validate_benchmark_count,
    validate_benchmark_counts,
    validate_benchmark_label,
)
# Imported by name so the handler body reads the way it did when this was one file. These are
# collector's singletons -- the live host table, the shared lock, the per-host state, the
# benchmark driver -- and the server only reads them.
from collector import BENCH, HOSTS, WEB_DIR, _lock, launch, snapshot, state

MAX_REQUEST_BYTES = 1024 * 1024
SESSION_TOKEN = secrets.token_urlsafe(32)
TEST_MODE = os.environ.get("DETERMINISM_LAB_TEST_MODE") == "1"
_HOST_MUTATION_LEASE = threading.RLock()
def load_catalog():
    """Load the canonical descriptor and reproducibility lock in their public API shape."""
    return descriptor_catalog.load_artifacts()


def _looks_like_ipv4(s):
    """Four dotted octets, each 0-255. Not a general address parser -- just enough that nothing
    from a browser reaches an ssh command line unless it is unmistakably an address."""
    parts = s.split(".")
    return len(parts) == 4 and all(p.isdigit() and len(p) <= 3 and 0 <= int(p) <= 255
                                   for p in parts)


def _path_is_within(root, target):
    """Platform-native containment check (works for both POSIX and Windows PurePaths)."""
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _body_host_id(body):
    """Return one strict JSON wire host ID; booleans/strings are not integer IDs."""
    value = body.get("host_id")
    if type(value) is not int or not 1 <= value <= 255:
        raise ValueError("host_id must be an integer between 1 and 255")
    return value


def _duplicate_host(entries, alias, exclude_host_id=None):
    """The registered machine matching an SSH target/address, if any."""
    resolved = control.resolve_address(alias)
    for entry in entries:
        if entry.host_id == exclude_host_id:
            continue
        if entry.alias.casefold() == alias.casefold():
            return entry, resolved or alias
        existing = control.resolve_address(entry.alias)
        if resolved and existing and existing == resolved:
            return entry, resolved
    return None, resolved


def _validated_host_updates(body):
    """Validate host fields without silently clamping or ignoring malformed settings."""
    updates = {}

    def string_field(key):
        value = body[key]
        if type(value) is not str:
            raise ValueError(f"{key} must be a string")
        return value

    if "name" in body:
        name = string_field("name").strip()
        if not 1 <= len(name) <= 60:
            raise ValueError("name must be between 1 and 60 characters")
        try:
            name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("name must be valid UTF-8 text") from exc
        if any(ord(character) < 32 or ord(character) == 127 for character in name):
            raise ValueError("name must not contain control characters")
        updates["name"] = name
    if "family" in body:
        family = string_field("family").strip()
        if family in ("auto", "unknown"):
            family = ""
        if family and family not in platform_profile.FAMILIES:
            raise ValueError("family must be a catalogued platform family or unknown")
        updates["family"] = family
    if "alias" in body:
        updates["alias"] = control.validate_ssh_target(string_field("alias"))
    enums = {
        "source": ("roce", "v4l2", "sim"),
        "sim_transport": ("memory", "pcie", "udp", "tcp"),
        "hsb_transport": ("auto", "roce", "sockets", "coe"),
    }
    for key, allowed in enums.items():
        if key in body:
            value = string_field(key)
            if value not in allowed:
                raise ValueError(f"{key} must be one of {', '.join(allowed)}")
            updates[key] = value
    if "hsb_ip" in body:
        value = string_field("hsb_ip").strip()
        if value and not _looks_like_ipv4(value):
            raise ValueError("hsb_ip must be an IPv4 address or empty")
        updates["hsb_ip"] = value or None
    patterns = {"video_device": r"/dev/video\d+", "video_format": r"[A-Za-z0-9]{1,4}"}
    for key, pattern in patterns.items():
        if key in body:
            value = string_field(key)
            if not re.fullmatch(pattern, value):
                raise ValueError(f"{key} is malformed")
            updates[key] = value
    ranges = {
        "video_width": (32, 7680), "video_height": (32, 4320),
        "hsb_digital_gain": (0, 255), "hsb_exposure": (-1, 65535),
        "hsb_analog_gain": (-1, 65535), "sim_width": (64, 16384),
        "sim_height": (64, 16384), "sim_bytes": (0, 268435456),
        "sim_chunk": (0, 65467), "expander": (0, 7),
    }
    for key, (lower, upper) in ranges.items():
        if key not in body:
            continue
        value = body[key]
        # JSON booleans are Python ints, and int(30.5)/int("30") silently changes the API type.
        # Settings are a strict JSON contract: callers must send an actual integral JSON number.
        if type(value) is not int:
            raise ValueError(f"{key} must be an integer JSON number")
        if not lower <= value <= upper:
            raise ValueError(f"{key} must be between {lower} and {upper}")
        updates[key] = value
    for key, (lower, upper) in {"video_fps": (1, 480), "sim_fps": (1, 1000)}.items():
        if key not in body:
            continue
        value = body[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)):
            raise ValueError(f"{key} must be a finite JSON number")
        if not lower <= float(value) <= upper:
            raise ValueError(f"{key} must be between {lower} and {upper}")
        updates[key] = value
    return updates


def _parse_hosts_arg(value):
    """Argparse type for a strict comma-separated host-id filter."""
    if value == "":
        return []
    parts = value.split(",")
    if any(not part.strip() for part in parts):
        raise argparse.ArgumentTypeError(
            "--hosts must be a comma-separated list of integer host IDs")
    try:
        hosts = [int(part) for part in parts]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "--hosts must be a comma-separated list of integer host IDs") from exc
    if any(not 1 <= host_id <= 255 for host_id in hosts):
        raise argparse.ArgumentTypeError("--hosts IDs must be between 1 and 255")
    if len(hosts) != len(set(hosts)):
        raise argparse.ArgumentTypeError("--hosts must not contain duplicate IDs")
    return hosts


def _parse_port_arg(value):
    """Argparse type for a TCP port, with an operator-facing error instead of bind failure."""
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("port must be an integer between 1 and 65535") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _benchmark_active():
    """Read the driver's mutation lease without depending on a browser's disabled controls."""
    run = getattr(BENCH, "run", None)
    return bool(isinstance(run, dict) and run.get("active"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ("/control", "/benchmark", "/hosts"):
            self.send_error(404)
            return
        if not TEST_MODE:
            origin = self.headers.get("Origin", "")
            parsed = urllib.parse.urlparse(origin)
            if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
                return self._json({"ok": False, "error": "mutating requests require a loopback Origin"}, 403)
            supplied = self.headers.get("X-Determinism-Token", "")
            if not supplied or not hmac.compare_digest(supplied, SESSION_TOKEN):
                return self._json({"ok": False, "error": "missing or invalid session token"}, 403)
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return self._json({"ok": False, "error": "invalid Content-Length"}, 400)
        if length < 0 or length > MAX_REQUEST_BYTES:
            return self._json({"ok": False, "error": "request body is too large"}, 413)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"ok": False, "error": "request body is not valid JSON"}, 400)
        if not isinstance(body, dict):
            return self._json({"ok": False, "error": "request body must be a JSON object"}, 400)
        return self._dispatch_post(body)

    def _dispatch_post(self, body):
        if self.path == "/hosts":
            with _HOST_MUTATION_LEASE:
                if _benchmark_active():
                    return self._json({
                        "ok": False,
                        "error": ("host operations are locked while a benchmark is active; "
                                  "stop the benchmark first"),
                    }, 409)
                return self._hosts(body)
        action = body.get("action", "")
        global_benchmark = (self.path == "/benchmark"
                            and action in ("run_all", "stop", "clear_results_all"))
        if not global_benchmark and "host_id" not in body:
            return self._json({"ok": False, "error": "host_id is required for this action"}, 400)
        try:
            host_id = None if global_benchmark else _body_host_id(body)
        except ValueError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        if self.path == "/benchmark":
            return self._benchmark(host_id, body)
        with _HOST_MUTATION_LEASE:
            if _benchmark_active():
                return self._json({
                    "ok": False,
                    "error": ("host controls are locked while a benchmark is active; use the "
                              "benchmark Stop action so capture cleanup remains coordinated"),
                }, 409)
            return self._control(host_id, action, body)

    def _control(self, host_id, action, body):
        """Execute one accepted manual host mutation while the shared lease is held."""
        # Graphics toggle: stop/start the desktop (gdm) on the measurement host. Xorg and the
        # desktop render on the measured GPU, so the action is serialized with benchmark start.
        if action == "graphics":
            if host_id not in HOSTS:
                return self._json({"ok": False, "error": "unknown host"}, 400)
            alias, _ = HOSTS[host_id]
            if "enabled" in body and not isinstance(body["enabled"], bool):
                return self._json({"ok": False, "error": "enabled must be a boolean"}, 400)
            want_on = bool(body.get("enabled", True))
            cmd = ("sudo systemctl start gdm" if want_on else "sudo systemctl stop gdm")
            try:
                alias = control.validate_ssh_target(alias)
                result = subprocess.run(
                    control.ssh_argv(
                        alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8") + [cmd],
                    capture_output=True, text=True, timeout=30)
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 502)
            if result.returncode:
                return self._json({"ok": False,
                                   "error": (result.stderr or result.stdout or
                                             "graphics action failed").strip()[-2000:]}, 502)
            with _lock:
                state[host_id]["graphics"] = want_on
            return self._json({"ok": True, "accepted": True})

        if host_id not in HOSTS or action not in ("start", "restart", "stop"):
            return self._json({"ok": False,
                               "error": ("unknown host" if host_id not in HOSTS
                                         else f"unknown control action {action!r}")}, 400)
        # Stop is an emergency lifecycle operation, not a replayable configuration. Stale staged
        # fields must never prevent it from terminating a workload.
        run_request = ({} if action == "stop" else
                       {key: value for key, value in body.items()
                        if key not in ("host_id", "action")})
        if action != "stop":
            validation_error = control.validate_run_request(
                run_request, platform_profile.PROFILES.get(host_id))
            if validation_error:
                return self._json({"ok": False, "error": validation_error}, 400)
        result = launch(host_id, action, run_request)
        code = 200 if not isinstance(result, dict) or result.get("ok", True) else 502
        return self._json(result if isinstance(result, dict) else {"ok": True}, code)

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
            alias = str(body.get("alias", ""))
            families = [{"slug": s, "label": f.label}
                        for s, f in sorted(platform_profile.FAMILIES.items(),
                                           key=lambda kv: kv[1].label)]
            if not alias:
                # No address: the caller just wants the family list, which is what the Settings
                # dropdown needs before anyone has typed anything.
                return self._json({"ok": True, "reachable": None, "probe": {},
                                   "family": None, "families": families})
            try:
                alias = control.validate_ssh_target(alias)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc), "families": families}, 400)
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
            alias = str(body.get("alias", ""))
            name = str(body.get("name", "") or alias).strip()
            family = str(body.get("family", "")).strip()
            if not alias:
                return self._json({"ok": False, "error": "no address given"}, 400)
            if not 1 <= len(name) <= 60:
                return self._json({"ok": False,
                                   "error": "name must be between 1 and 60 characters"}, 400)
            if family not in ("", "auto", "unknown") and family not in platform_profile.FAMILIES:
                return self._json({"ok": False,
                                   "error": "family must be a catalogued platform family or unknown"},
                                  400)
            try:
                alias = control.validate_ssh_target(alias)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)

            # ALREADY IN THE LAB? Compare RESOLVED addresses, not the strings that were typed.
            # "mini" and "192.0.2.143" are the same machine, and the registry stores whichever
            # one the operator happened to use first.
            #
            # This is not a tidiness rule. Registering one machine twice gives it two host_ids,
            # and host_id is what run filenames and the wire record's own field are keyed on --
            # so both entries tail the SAME run file, each believing it owns it, and the two tabs
            # show the same numbers under different names. The failure that produced this check
            # was quieter still: an address was mistyped as another bench machine's, the probe
            # dutifully reported what it found there, and the new tab was labelled with the right
            # platform for the wrong box.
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
            # Keep what the board called itself even when we recognised it: it is the display name
            # for a platform we do NOT know, and the tooltip's corroboration for one we do.
            reported = (probe.get("product") or probe.get("model") or "")[:120]
            source = str(body.get("source", "sim"))
            if source not in ("roce", "v4l2", "sim"):
                return self._json({"ok": False, "error": "source must be roce, v4l2, or sim"}, 400)
            ip = str(body.get("hsb_ip", "")).strip()
            if ip and not _looks_like_ipv4(ip):
                return self._json({"ok": False, "error": "hsb_ip must be an IPv4 address"}, 400)
            try:
                expander = (int(body["expander"])
                            if str(body.get("expander", "")).strip() != "" else None)
            except (TypeError, ValueError):
                return self._json({"ok": False, "error": "expander must be an integer"}, 400)
            if expander is not None and not 0 <= expander <= 7:
                return self._json({"ok": False, "error": "expander must be between 0 and 7"}, 400)
            try:
                def add_entry(current):
                    duplicate, address = _duplicate_host(current, alias)
                    if duplicate:
                        raise ValueError(
                            f"{address} is already host {duplicate.host_id} "
                            f'("{duplicate.name}", registered as "{duplicate.alias}"). '
                            "Rename or remove that one first.")
                    used = {entry.host_id for entry in current}
                    host_id = next((value for value in range(1, 256) if value not in used), None)
                    if host_id is None:
                        raise ValueError("the v3 wire format has no free host IDs")
                    entry = platform_profile.HostEntry(
                        host_id=host_id, name=name, alias=alias, family=family,
                        reported_product=reported, source=source, hsb_ip=(ip or None),
                        expander=expander)
                    current.append(entry)
                    return entry

                added = platform_profile.mutate_registry(add_entry)
            except (RuntimeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            host_id = added.host_id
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
                               "device_uuid": added.device_uuid,
                               "family": family or None, "probe": probe,
                               "restart_required": False,
                               "note": "Added, and being watched now. Set it up with agents."})

        if op == "update":
            try:
                host_id = _body_host_id(body)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            try:
                updates = _validated_host_updates(body)

                def update_entry(current):
                    entry = next((item for item in current if item.host_id == host_id), None)
                    if entry is None:
                        raise LookupError(f"no host {host_id}")
                    if "alias" in updates:
                        duplicate, address = _duplicate_host(
                            current, updates["alias"], exclude_host_id=host_id)
                        if duplicate:
                            raise ValueError(
                                f"{address} is already host {duplicate.host_id} "
                                f'("{duplicate.name}", registered as "{duplicate.alias}")')
                    for key, value in updates.items():
                        setattr(entry, key, value)
                    return entry

                platform_profile.mutate_registry(update_entry)
            except LookupError as exc:
                return self._json({"ok": False, "error": str(exc)}, 404)
            except (RuntimeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            # A connection-coordinate change gives the watcher a new identity; the old tail exits
            # and this starts the replacement immediately. Other edits must not start workers in
            # an embedding/test process that never asked the collector to run.
            if "alias" in updates:
                collector.ensure_watched(host_id)
            p = platform_profile.PROFILES.get(host_id)
            return self._json({"ok": True, "profile": p.ui_dict() if p else None})

        if op == "probe_camera":
            # The webcam twin of probe_bridge, delegating to the same detection the automatic path
            # runs so the hand-pressed button cannot answer differently from the automatic one.
            try:
                host_id = _body_host_id(body)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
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
            try:
                host_id = _body_host_id(body)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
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
            try:
                host_id = _body_host_id(body)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            try:
                def remove_entry(current):
                    index = next((i for i, entry in enumerate(current)
                                  if entry.host_id == host_id), None)
                    if index is None:
                        raise LookupError(f"no host {host_id}")
                    return current.pop(index)

                platform_profile.mutate_registry(remove_entry)
            except LookupError as exc:
                return self._json({"ok": False, "error": str(exc)}, 404)
            except RuntimeError as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            with _lock:
                state.pop(host_id, None)
            return self._json({"ok": True})

        return self._json({"ok": False, "error": f"unknown op '{op}'"}, 400)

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
            if ids is not None and (not isinstance(ids, list)
                                    or any(not isinstance(value, int) for value in ids)):
                return self._json({"ok": False, "error": "exp_ids must be an integer array"}, 400)
            # Atomically publish the active benchmark state against manual host/control actions.
            # ThreadingHTTPServer can otherwise pass both independent "not active" checks before
            # either request mutates state.
            with _HOST_MUTATION_LEASE:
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
            try:
                config = body["config"] if "config" in body else {}
                validation_error = control.validate_run_request(
                    config, platform_profile.PROFILES.get(host_id))
                if validation_error:
                    return self._json({"ok": False, "error": validation_error}, 400)
                config = control.canonicalize_run_request(config)
                repeats, samples = validate_benchmark_counts(
                    body.get("repeats", 1),
                    body.get("samples", BENCHMARK_DEFAULT_SAMPLES),
                )
                label = validate_benchmark_label(body.get("label", ""))
                exp = BENCH.register(host_id, config, label,
                                     repeats, samples)
            except (TypeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            return self._json({"ok": True, "experiment": exp})
        if action == "update_exp":
            try:
                exp_id = int(body.get("id", 0))
                repeats = (validate_benchmark_count("repeats", body["repeats"])
                           if body.get("repeats") is not None else None)
                samples = (validate_benchmark_count("samples", body["samples"])
                           if body.get("samples") is not None else None)
                label = (validate_benchmark_label(body["label"])
                         if body.get("label") is not None else None)
                ok, err = BENCH.update(host_id, exp_id, label=label,
                                       repeats=repeats, samples=samples)
            except (TypeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
        if action == "unregister":
            try:
                BENCH.unregister(host_id, int(body.get("id", 0)))
            except (TypeError, ValueError):
                return self._json({"ok": False, "error": "id must be an integer"}, 400)
            return self._json({"ok": True})
        if action == "clear_queue":
            BENCH.clear_queue(host_id)
            return self._json({"ok": True})
        if action == "clear_results":
            BENCH.clear_results(host_id)
            return self._json({"ok": True})
        if action == "run":
            ids = body.get("exp_ids")
            if ids is not None and (not isinstance(ids, list)
                                    or any(not isinstance(value, int) for value in ids)):
                return self._json({"ok": False, "error": "exp_ids must be an integer array"}, 400)
            with _HOST_MUTATION_LEASE:
                ok, err = BENCH.start([host_id], ids if isinstance(ids, list) else None)
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
        return self._json({"ok": False, "error": "unknown action"}, 400)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._serve_page()
        if self.path == "/stream":
            return self._serve_stream()
        if self.path.split("?", 1)[0] == "/api/catalog":
            return self._serve_catalog()
        if self.path.startswith("/benchmark/export"):
            return self._serve_export()
        if self.path.startswith("/logs"):
            return self._serve_logs()
        if (self.path.startswith("/js/") or self.path.startswith("/css/")
                or self.path.startswith("/vendor/")):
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
        if not _path_is_within(WEB_DIR.resolve(), target):
            self.send_error(404)
            return
        if not target.is_file() or target.suffix.lower() not in (".js", ".css", ".txt"):
            self.send_error(404)
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        # Same no-cache rule as the page: these change constantly during development and a browser
        # executing yesterday's copy of one file while the rest are current is the worst of both.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_catalog(self):
        """Publish the versioned repo catalog without making the browser duplicate it."""
        try:
            catalog = load_catalog()
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return self._json({"ok": False, "error": f"catalog is invalid: {exc}"}, 500)
        return self._json({"ok": True, **catalog})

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
        try:
            host_id = int(q["host_id"][0]) if q.get("host_id") else None
        except (TypeError, ValueError):
            return self._json({"ok": False, "error": "host_id must be an integer"}, 400)
        fmt = (q.get("fmt") or ["csv"])[0]
        if fmt == "bundle":
            body = BENCH.result_bundle(host_id)
            ctype, ext = "application/zip", "zip"
        elif fmt == "json":
            body = (json.dumps(BENCH.export_rows(host_id), indent=1) + "\n").encode()
            ctype, ext = "application/json", "json"
        elif fmt == "csv":
            body = BENCH.csv(host_id).encode()
            ctype, ext = "text/csv", "csv"
        else:
            return self._json({"ok": False, "error": "fmt must be csv, json, or bundle"}, 400)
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
        body = body.replace(b"__SESSION_TOKEN__", SESSION_TOKEN.encode())
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        # This file changes constantly during development and the browser has no way to know.
        # Never cache it.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
                         "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                         "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_stream(self):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
        except OSError:
            return
        while True:
            # Keep snapshot/JSON construction outside the disconnect handler. A serialization bug
            # is a server defect and must remain visible; only socket writes are expected to fail
            # when a browser closes an SSE connection (ConnectionAbortedError on Windows).
            payload = f"data: {json.dumps(snapshot())}\n\n".encode()
            try:
                self.wfile.write(payload)
                self.wfile.flush()
            except OSError:
                return
            time.sleep(1 / 15)


def main():
    # Fail before spawning SSH workers or serving a page. A dangling descriptor reference would
    # otherwise hide controls or label metrics incorrectly while the UI still looked healthy.
    load_catalog()
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-port", type=_parse_port_arg, default=8000)
    ap.add_argument("--registry", type=Path,
                    help="controller registry path (forwarded by labctl)")
    ap.add_argument("--ssh-config", type=Path,
                    help="OpenSSH config file used by every dashboard target operation")
    ap.add_argument("--identity", type=Path,
                    help="OpenSSH identity file used by every dashboard target operation")
    ap.add_argument("--ssh-port", type=_parse_port_arg,
                    help="OpenSSH target port used by every dashboard operation")
    ap.add_argument("--proxy-jump", type=control.validate_ssh_target,
                    help="OpenSSH jump target used by every dashboard operation")
    # WHICH MACHINES: the registry, unless you say otherwise.
    #
    # This used to default to "1,2,3" -- three ids hardcoded on a command line, which meant the
    # lab's membership lived in whatever someone last typed. Now dashboard/registry.json is the
    # persistent answer to "what is in this lab", so it is also the answer here. Onboarding a
    # machine from Settings and restarting is enough; nobody has to remember to widen a flag.
    #
    # --hosts survives as a FILTER, for watching a subset without removing the rest -- useful when
    # one box is being rebuilt, or when you deliberately want one bridge host at a time.
    ap.add_argument("--hosts", type=_parse_hosts_arg, default=None,
                    help="comma host_ids to pull (default: every host in the registry)")
    args = ap.parse_args()
    if args.registry is not None:
        platform_profile.REGISTRY_PATH = args.registry.resolve()
    control.configure_ssh(
        config_file=args.ssh_config.resolve() if args.ssh_config is not None else None,
        identity_file=args.identity.resolve() if args.identity is not None else None,
        port=args.ssh_port,
        proxy_jump=args.proxy_jump,
    )
    registry_ids = sorted(platform_profile.profiles())
    if args.hosts is not None:
        wanted = args.hosts
        unknown = [h for h in wanted if h not in registry_ids]
        if unknown:
            ap.error(
                f"--hosts names {unknown}, which are not in the registry "
                f"({platform_profile.REGISTRY_PATH}). Known: {registry_ids}")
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
    only = set(wanted) if args.hosts is not None else None
    for hid in wanted:
        collector.ensure_watched(hid)
    threading.Thread(target=collector.watch_registry, args=(only,), daemon=True).start()
    named = ", ".join(f"{h}:{platform_profile.profiles()[h].name}" for h in wanted)
    print(f"[dashboard] pulling {named or '(none)'} via ssh tail"
          f"{'' if args.hosts is not None else ' (all hosts in the registry)'}")
    print(f"[dashboard] open http://localhost:{args.http_port}")
    ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler).serve_forever()


if __name__ == "__main__":
    # The tails belong to the collector but must be reaped by whoever owns the process, which is
    # this one. Killing the dashboard without this orphans an ssh per host and they keep
    # streaming from the devkits forever.
    collector.install_tail_reaping()
    main()
