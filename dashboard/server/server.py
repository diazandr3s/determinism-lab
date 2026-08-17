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
    GET  /api/benchmark/status bounded controller-local benchmark progress, no target I/O
    POST /benchmark/export    token-protected CSV, JSON, or bounded evidence bundle
    POST /logs/download       complete log for the latest stopped dashboard-launched live run
    POST /control             start / restart / stop the app, toggle the desktop
    POST /benchmark           register, run and clear experiments
    POST /hosts               the device registry: probe, add, rename, remove
"""

import argparse
import contextlib
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ``labctl dashboard`` and field runbooks execute this file directly. Resolve repository imports
# from the file location, independent of the caller's working directory.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import collector
import control
from labctl import catalog as descriptor_catalog
import platform_profile
from labctl.request_schema import (
    BENCHMARK_DEFAULT_SAMPLES,
    BENCHMARK_STATUS_SCHEMA,
    validate_benchmark_count,
    validate_benchmark_counts,
    validate_benchmark_label,
)
from labctl.errors import ValidationError
from labctl.registry import DeviceOperationLease
from labctl.service import DeviceService
# Imported by name so the handler body reads the way it did when this was one file. These are
# collector's singletons -- the live host table, the shared lock, the per-host state, the
# benchmark driver -- and the server only reads them.
from collector import BENCH, HOSTS, WEB_DIR, _lock, launch, snapshot, state

MAX_REQUEST_BYTES = 1024 * 1024
SESSION_TOKEN = secrets.token_urlsafe(32)
HTTP_PORT = 8000
# The bypass exists only for an imported in-process unit-test handler. A field user invoking
# this file directly must never inherit a developer shell variable that disables Host, Origin,
# and session-token checks.
TEST_MODE = (__name__ != "__main__"
             and os.environ.get("DETERMINISM_LAB_TEST_MODE") == "1")
_HOST_MUTATION_LEASE = threading.RLock()


def _failed_launch_log(error, device_log="", command=None, *, downloadable=False):
    """Preserve a launcher failure when no managed unit existed to create a device log."""
    error = str(error or "remote launcher failed").strip()[-4000:]
    device_log = str(device_log or "").strip()
    if downloadable:
        parts = [
            "Determinism Lab launch diagnostic",
            "",
            "The application did not start, so no application runtime log was created.",
            "",
            "Device command:",
            str(command or "(unavailable)"),
            "",
            "Launcher error:",
            error,
        ]
        if device_log:
            parts.extend(("", "Runtime log read:", device_log[-1000:]))
        return "\n".join(parts) + "\n"
    parts = [
        "The application did not start, so no application runtime log was created.",
        "",
        "Launcher error:",
        error,
    ]
    if device_log and device_log != "(empty)":
        parts.extend(("", "Runtime log read:", device_log))
    return "\n".join(parts)


@contextlib.contextmanager
def _device_operation_lease(host_ids):
    """Lease immutable identities and reject a recycled host slot after acquisition."""
    profiles = platform_profile.profiles()
    expected = {host_id: profiles[host_id] for host_id in host_ids if host_id in profiles}
    if len(expected) != len(set(host_ids)):
        raise ValidationError("one or more target hosts are no longer registered")
    keys = []
    for profile in expected.values():
        keys.append("device-uuid:" + profile.device_uuid)
        if profile.target_fingerprint_sha256:
            keys.append("target-fingerprint:" + profile.target_fingerprint_sha256)
    with DeviceOperationLease(
            platform_profile.REGISTRY_PATH, keys,
            owner_token=collector._dashboard_lease_owner()):
        current = platform_profile.profiles()
        for host_id, prior in expected.items():
            if (host_id not in current
                    or current[host_id].device_uuid != prior.device_uuid):
                raise ValidationError(
                    f"host {host_id} changed physical identity while waiting for its lease")
        yield expected


@contextlib.contextmanager
def _benchmark_state_lease(host_ids):
    """Serialize durable queue/result edits without reserving the measured hardware.

    Live collectors legitimately reserve a target for short SSH reads. Queue metadata lives on
    the controller, so making those edits take the physical-device lease caused this dashboard to
    reject its own Delete/Edit requests. Benchmark runs take both lease domains; ordinary probes
    take only the device domain.
    """
    profiles = platform_profile.profiles()
    expected = {host_id: profiles[host_id] for host_id in host_ids if host_id in profiles}
    if len(expected) != len(set(host_ids)):
        raise ValidationError("one or more benchmark hosts are no longer registered")
    keys = ["benchmark-state:" + profile.device_uuid for profile in expected.values()]
    with DeviceOperationLease(
            platform_profile.REGISTRY_PATH, keys,
            owner_token=collector._dashboard_lease_owner()):
        current = platform_profile.profiles()
        for host_id, prior in expected.items():
            if host_id not in current or current[host_id].device_uuid != prior.device_uuid:
                raise ValidationError(
                    f"host {host_id} changed physical identity while waiting for benchmark state")
        yield expected


@contextlib.contextmanager
def _host_maintenance(host_id):
    """Pause this dashboard's workers before one manual target mutation.

    The shared dashboard lease owner is intentionally re-entrant across worker threads, so the
    advisory lease alone cannot exclude an in-process probe. Quiet acknowledgement is the missing
    in-process half of that contract.
    """
    quiet_started = False
    try:
        quiet_started = collector.quiet_begin(
            host_id, require_reader_ack=False, reason="maintenance")
        if not quiet_started:
            raise ValidationError(
                "live monitoring did not pause in time; no device action was performed")
        with _device_operation_lease([host_id]) as profiles:
            yield profiles
    finally:
        # quiet_begin leaves the host marked quiet on timeout so new activity cannot race cleanup.
        # Always release that marker before returning an error to the browser.
        if quiet_started or collector.is_quiet(host_id):
            collector.quiet_end(host_id)


def _alias_operation_lease(entries, alias):
    entry = next((item for item in entries if item.alias.casefold() == alias.casefold()), None)
    keys = (["device-uuid:" + entry.device_uuid]
            if entry else ["unregistered-target:" + alias.casefold()])
    if entry and entry.target_fingerprint_sha256:
        keys.append("target-fingerprint:" + entry.target_fingerprint_sha256)
    return DeviceOperationLease(platform_profile.REGISTRY_PATH, keys)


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


def _invalidate_readiness_for_host_updates(entry, changed_fields):
    """Fail closed when identity, platform, or source facts change.

    A display-name or source-selection edit is metadata-only. Cabling/configuration edits stale
    only the affected source, while physical identity/platform changes invalidate the whole host.
    """
    changed_fields = set(changed_fields)
    changed_fields = set(changed_fields) - {"name"}
    if not changed_fields:
        return
    selection_fields = {"source", "source_preference"}
    if changed_fields <= selection_fields:
        selected = {"roce": "hsb", "v4l2": "v4l2", "sim": "synthetic"}[entry.source]
        platform_profile.select_source_readiness(entry, selected)
        return
    if changed_fields & {"alias", "family"}:
        entry.setup_complete = False
        reason = ("SSH target changed; re-onboard to verify the bound physical target"
                  if "alias" in changed_fields
                  else "platform family changed; re-onboard with the reviewed platform profile")
        entry.readiness = {"status": "not_started", "stale_reason": reason}
        return

    # Peripheral/configuration edits stale only their own source. Operational application and
    # independently validated source evidence remain current. Source-selection itself was handled
    # above and is never a cabling mutation.
    hsb_probe_fields = {"hsb_ip", "expander"}
    hsb_config_fields = {
        "hsb_transport", "hsb_digital_gain", "hsb_exposure", "hsb_analog_gain",
    }
    v4l2_fields = {
        "video_device", "video_width", "video_height", "video_format", "video_fps",
    }
    sim_fields = {
        "sim_transport", "sim_width", "sim_height", "sim_bytes", "sim_fps", "sim_chunk",
    }
    affected = changed_fields & (hsb_probe_fields | hsb_config_fields | v4l2_fields)
    if affected:
        if affected & (hsb_probe_fields | hsb_config_fields):
            platform_profile.invalidate_source_readiness(
                entry,
                "HSB cabling or configuration changed; re-probe and revalidate HSB",
                source="hsb", require_probe=bool(affected & hsb_probe_fields),
            )
        if affected & v4l2_fields:
            platform_profile.invalidate_source_readiness(
                entry,
                "V4L2 device or mode changed; re-probe and revalidate V4L2",
                source="v4l2", require_probe=True,
            )
            entry.video_endpoint_fingerprint_sha256 = None
        remaining = changed_fields - affected - selection_fields
        if not remaining or remaining <= sim_fields:
            if changed_fields & selection_fields:
                selected = {"roce": "hsb", "v4l2": "v4l2", "sim": "synthetic"}[entry.source]
                platform_profile.select_source_readiness(entry, selected)
            return
    elif changed_fields <= sim_fields:
        return

    entry.setup_complete = False
    readiness = dict(entry.readiness or {})
    for key in (
        "source_probe", "selected_source", "source_evidence", "qualification_scope",
        "validated_sources",
        "ptp", "source_clean", "application_data", "last_valid_run",
    ):
        readiness.pop(key, None)
    readiness.update({
        "status": "needs_setup",
        "stale_reason": "source or cabling settings changed; probe again before measuring",
    })
    entry.readiness = readiness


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


def _valid_http_host(value):
    """Reject DNS-rebinding and authority-confusion shapes before serving any route."""
    if not isinstance(value, str):
        return False
    allowed = {f"localhost:{HTTP_PORT}", f"127.0.0.1:{HTTP_PORT}"}
    if HTTP_PORT == 80:
        allowed.update({"localhost", "127.0.0.1"})
    return value.strip().casefold() in allowed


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
        if not TEST_MODE and not _valid_http_host(self.headers.get("Host")):
            return self._json({"ok": False, "error": "request Host is not this loopback server"}, 403)
        if self.path not in (
                "/control", "/benchmark", "/benchmark/export", "/hosts", "/logs",
                "/logs/download"):
            self.send_error(404)
            return
        if not TEST_MODE:
            origin = self.headers.get("Origin", "")
            parsed = urllib.parse.urlparse(origin)
            origin_port = parsed.port if parsed.port is not None else 80
            if (parsed.scheme != "http"
                    or parsed.hostname not in ("localhost", "127.0.0.1")
                    or origin_port != HTTP_PORT):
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
        if self.path == "/benchmark/export":
            # Bundle construction snapshots rows and then reads their bounded raw-evidence files.
            # Serialize it with result clearing/host edits so those files cannot disappear between
            # the snapshot and read. Background capture append remains isolated by Bench._lock.
            with _HOST_MUTATION_LEASE:
                return self._serve_export(body)
        if self.path == "/hosts":
            with _HOST_MUTATION_LEASE:
                if _benchmark_active():
                    return self._json({
                        "ok": False,
                        "error": ("host operations are locked while a benchmark is active; "
                                  "stop the benchmark first"),
                    }, 409)
                # Existing-device source/config operations share the physical target with the
                # dashboard's background probes. Pause and drain those probes before taking the
                # cross-process lease, exactly as /control does. Without this, a harmless GPU poll
                # could own the lease for a fraction of a second and randomly reject a button
                # press from this same dashboard.
                host_op = body.get("op", "")
                if host_op in {"update", "remove", "probe_camera", "probe_bridge"}:
                    try:
                        host_id = _body_host_id(body)
                    except ValueError:
                        # Let _hosts return its operation-specific validation response.
                        return self._hosts(body)
                    if host_id in platform_profile.profiles():
                        try:
                            with _host_maintenance(host_id):
                                return self._hosts(
                                    body, lease_owner=collector._dashboard_lease_owner())
                        except ValidationError as exc:
                            return self._json({"ok": False, "error": str(exc)}, 409)
                return self._hosts(body)
        action = body.get("action", "")
        global_benchmark = (self.path == "/benchmark"
                            and action in (
                                "run_all", "stop", "clear_queue_all", "clear_results_all"))
        if not global_benchmark and "host_id" not in body:
            return self._json({"ok": False, "error": "host_id is required for this action"}, 400)
        try:
            host_id = None if global_benchmark else _body_host_id(body)
        except ValueError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        if self.path == "/benchmark":
            with _HOST_MUTATION_LEASE:
                try:
                    return self._benchmark(host_id, body)
                except OSError as exc:
                    return self._json({
                        "ok": False,
                        "error": f"benchmark state could not be persisted: {exc}",
                    }, 507)
                except ValidationError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 409)
        if self.path == "/logs":
            with _HOST_MUTATION_LEASE:
                return self._logs(host_id, body)
        if self.path == "/logs/download":
            with _HOST_MUTATION_LEASE:
                return self._download_log(host_id)
        with _HOST_MUTATION_LEASE:
            if _benchmark_active():
                return self._json({
                    "ok": False,
                    "error": ("host controls are locked while a benchmark is active; use the "
                              "benchmark Stop action so capture cleanup remains coordinated"),
                }, 409)
            if host_id not in HOSTS:
                return self._control(host_id, action, body)
            try:
                with _host_maintenance(host_id):
                    return self._control(host_id, action, body)
            except ValidationError as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)

    def _control(self, host_id, action, body):
        """Execute one accepted manual host mutation while the shared lease is held."""
        # Graphics toggle: stop/start the desktop (the host's display manager) on the measurement
        # host. Xorg and the desktop render on the measured GPU, so the action is serialized with
        # benchmark start.
        if action == "graphics":
            if host_id not in HOSTS:
                return self._json({"ok": False, "error": "unknown host"}, 400)
            alias, _ = HOSTS[host_id]
            if "enabled" in body and not isinstance(body["enabled"], bool):
                return self._json({"ok": False, "error": "enabled must be a boolean"}, 400)
            want_on = bool(body.get("enabled", True))
            device = platform_profile.PROFILES.get(host_id)
            fingerprint = str(
                getattr(device, "target_fingerprint_sha256", "") or ""
            )
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                return self._json({
                    "ok": False,
                    "error": "device has no bound target fingerprint; re-run labctl onboard",
                }, 409)
            # Which service owns the desktop is host policy (gdm3, lightdm, sddm), so let the
            # target resolve systemd's display-manager.service alias. Naming gdm here starts a
            # second display manager beside the live one and takes the colleague's session down.
            # The transition is skipped when the host already holds the requested state.
            expected_state = "active" if want_on else "inactive"
            lifecycle = (
                'dm=$(systemctl show display-manager.service -p Id --value 2>/dev/null'
                ' || true); '
                'case "$dm" in \'\'|display-manager.service) '
                "{ echo 'no display-manager.service on this target; refusing graphics mutation'"
                ' >&2; exit 44; } ;; esac; '
                'if [ "$(systemctl is-active "$dm" 2>/dev/null || true)" != '
                f'"{expected_state}" ]; then '
                f'sudo -n systemctl {"start" if want_on else "stop"} "$dm"; fi'
            )
            cmd = (
                "machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } "
                "| tr -d '[:space:]'); "
                "product_uuid=$({ cat /sys/class/dmi/id/product_uuid "
                "2>/dev/null || true; } | tr -d '[:space:]'); "
                "actual=$(printf 'machine-id=%s\\nproduct-uuid=%s\\n' "
                '"$machine_id" "$product_uuid" | sha256sum | cut -d\' \' -f1); '
                f"[ -n \"$machine_id\" ] && [ \"$actual\" = \"{fingerprint}\" ] || "
                "{ echo 'target fingerprint mismatch; refusing graphics mutation' >&2; exit 42; }; "
                + lifecycle
                + "; observed=$(systemctl is-active \"$dm\" 2>/dev/null || true); "
                + "printf 'graphics_state=%s\\n' \"$observed\"; "
                + "printf 'graphics_display_manager=%s\\n' \"$dm\"; "
                + f"[ \"$observed\" = \"{expected_state}\" ] || "
                + "{ echo 'display manager state verification failed' >&2; exit 43; }"
            )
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
            observed_match = re.search(
                r"^graphics_state=(active|inactive)$", result.stdout or "", re.MULTILINE)
            if not observed_match or observed_match.group(1) != expected_state:
                return self._json({
                    "ok": False,
                    "error": ("graphics action returned no matching display manager state "
                              "attestation"),
                }, 502)
            observed_at = time.time()
            with _lock:
                state[host_id]["graphics"] = want_on
                state[host_id]["graphics_observed_at"] = observed_at
                state[host_id]["graphics_observation_source"] = "control_verified"
            return self._json({
                "ok": True,
                "accepted": True,
                "graphics_enabled": want_on,
                "graphics_observed_at": observed_at,
                "observation_source": "control_verified",
            })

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

    def _hosts(self, body, lease_owner=None):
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
            # This is read-only. Reachability and physical identity are prerequisites for adding
            # a row: the dashboard must not create a permanently "unreachable" placeholder for a
            # target it has never contacted.
            alias = body.get("alias", "")
            families = [{"slug": s, "label": f.label}
                        for s, f in sorted(platform_profile.FAMILIES.items(),
                                           key=lambda kv: kv[1].label)]
            if alias == "":
                # No address: the caller just wants the family list, which is what the Settings
                # dropdown needs before anyone has typed anything.
                return self._json({"ok": True, "reachable": None, "probe": {},
                                   "family": None, "families": families})
            try:
                if type(alias) is not str:
                    raise ValueError("alias must be a string")
                alias = control.validate_ssh_target(alias)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc), "families": families}, 400)
            try:
                with _alias_operation_lease(entries, alias):
                    rc, fields = control.ssh_probe(alias)
            except ValidationError as exc:
                return self._json({"ok": False, "error": str(exc), "families": families}, 409)
            fam = platform_profile.recognise(fields) if rc == 0 else None
            return self._json({
                "ok": rc == 0, "reachable": rc == 0,
                # Everything the probe saw, so an operator can tell "unrecognised platform" from
                # "the box answered but has no GPU" without reading the server's log.
                "probe": fields,
                "family": fam,
                "onboarding_state": "onboarding_required" if rc == 0 else "unreachable",
                "families": families,
                **({"error": fields.get("error", "SSH identity probe failed")}
                   if rc != 0 else {}),
            }, 200 if rc == 0 else 502)

        if op == "add":
            try:
                alias_value = body.get("alias", "")
                if type(alias_value) is not str or not alias_value:
                    raise ValueError("alias must be a non-empty string")
                name_value = body.get("name", "")
                if name_value in (None, ""):
                    name_value = alias_value
                candidate = {
                    "alias": alias_value,
                    "name": name_value,
                    "family": body.get("family", ""),
                    "source": body.get("source", "sim"),
                    "hsb_ip": body.get("hsb_ip", ""),
                }
                if body.get("expander") not in (None, ""):
                    candidate["expander"] = body["expander"]
                validated = _validated_host_updates(candidate)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            alias = validated["alias"]
            name = validated["name"]
            family = validated["family"]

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
            # Adding always proves SSH reachability and binds the logical registry row to a
            # privacy-safe target fingerprint. An explicit family remains useful, but it cannot
            # override contradictory facts reported by a platform we recognise.
            try:
                with _alias_operation_lease(entries, alias):
                    rc, probe = control.ssh_probe(alias)
            except ValidationError as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            if rc != 0:
                return self._json({
                    "ok": False,
                    "reachable": False,
                    "onboarding_state": "unreachable",
                    "error": probe.get("error", "SSH identity probe failed"),
                    "probe": probe,
                }, 502)
            fingerprint = str(probe.get("target_fingerprint_sha256") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                return self._json({
                    "ok": False,
                    "reachable": True,
                    "onboarding_state": "identity_unavailable",
                    "error": "device answered SSH but did not provide a valid identity fingerprint",
                    "probe": probe,
                }, 409)
            detected_family = platform_profile.recognise(probe) or ""
            explicit_family = family not in ("", "auto", "unknown")
            if explicit_family and detected_family and family != detected_family:
                return self._json({
                    "ok": False,
                    "reachable": True,
                    "onboarding_state": "identity_mismatch",
                    "error": (f"selected family {family!r} conflicts with device-reported "
                              f"family {detected_family!r}"),
                    "probe": probe,
                    "family": detected_family,
                }, 409)
            family = family if explicit_family else detected_family
            # Keep what the board called itself even when we recognised it: it is the display name
            # for a platform we do NOT know, and the tooltip's corroboration for one we do.
            reported = (probe.get("product") or probe.get("model") or "")[:120]
            source = validated["source"]
            ip = validated.get("hsb_ip")
            expander = validated.get("expander")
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
                        reported_product=reported, source=source, hsb_ip=ip,
                        expander=expander,
                        target_fingerprint_sha256=fingerprint,
                        source_preference={
                            "roce": "hsb", "v4l2": "v4l2", "sim": "synthetic",
                        }[source])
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
                               "reachable": True,
                               "onboarding_state": "onboarding_required",
                               "next": DeviceService.guidance(alias, name, source),
                               "restart_required": False,
                               "note": "Device verified and added. Onboarding is the next step."})

        if op == "update":
            try:
                host_id = _body_host_id(body)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            expected = by_id.get(host_id)
            if expected is None:
                return self._json({"ok": False, "error": f"no host {host_id}"}, 404)
            expected_uuid = expected.device_uuid
            try:
                updates = _validated_host_updates(body)

                def update_entry(current):
                    entry = next((item for item in current
                                  if item.device_uuid == expected_uuid), None)
                    if entry is None:
                        raise LookupError(
                            f"host {host_id} changed identity while waiting for its lease")
                    if "alias" in updates:
                        duplicate, address = _duplicate_host(
                            current, updates["alias"], exclude_host_id=host_id)
                        if duplicate:
                            raise ValueError(
                                f"{address} is already host {duplicate.host_id} "
                                f'("{duplicate.name}", registered as "{duplicate.alias}")')
                    changed = {
                        key for key, value in updates.items() if getattr(entry, key) != value
                    }
                    for key, value in updates.items():
                        setattr(entry, key, value)
                    if "source" in updates:
                        preference = {
                            "roce": "hsb", "v4l2": "v4l2", "sim": "synthetic",
                        }[updates["source"]]
                        if entry.source_preference != preference:
                            entry.source_preference = preference
                            changed.add("source_preference")
                    _invalidate_readiness_for_host_updates(entry, changed)
                    return entry

                keys = ["device-uuid:" + expected_uuid]
                if expected.target_fingerprint_sha256:
                    keys.append("target-fingerprint:" + expected.target_fingerprint_sha256)
                with DeviceOperationLease(
                        platform_profile.REGISTRY_PATH, keys, owner_token=lease_owner):
                    platform_profile.mutate_registry(update_entry)
            except LookupError as exc:
                return self._json({"ok": False, "error": str(exc)}, 404)
            except (RuntimeError, ValueError, ValidationError) as exc:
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
            expected = by_id.get(host_id)
            if expected is None:
                return self._json({"ok": False, "error": f"no host {host_id}"}, 404)
            expected_uuid = expected.device_uuid
            try:
                def remove_entry(current):
                    index = next((i for i, entry in enumerate(current)
                                  if entry.device_uuid == expected_uuid), None)
                    if index is None:
                        raise LookupError(
                            f"host {host_id} changed identity while waiting for its lease")
                    return current.pop(index)

                keys = ["device-uuid:" + expected_uuid]
                if expected.target_fingerprint_sha256:
                    keys.append("target-fingerprint:" + expected.target_fingerprint_sha256)
                with DeviceOperationLease(
                        platform_profile.REGISTRY_PATH, keys, owner_token=lease_owner):
                    platform_profile.mutate_registry(remove_entry)
            except LookupError as exc:
                return self._json({"ok": False, "error": str(exc)}, 404)
            except (RuntimeError, ValidationError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            with _lock:
                state.pop(host_id, None)
            return self._json({"ok": True})

        return self._json({"ok": False, "error": f"unknown op '{op}'"}, 400)

    def _benchmark(self, host_id, body):
        """Registry + driver control. One endpoint, an `action` field, same shape as /control."""
        action = body.get("action", "")
        if action in {
            "register", "update_exp", "unregister", "clear_queue", "clear_results",
            "clear_queue_all", "clear_results_all", "validate_source",
        } and _benchmark_active():
            return self._json({
                "ok": False,
                "error": "benchmark queue/results are immutable while a run is active",
            }, 409)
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
        if action == "clear_queue_all":
            with _benchmark_state_lease(sorted(HOSTS)):
                BENCH.clear_queue_all()
            return self._json({"ok": True})
        if action == "clear_results_all":
            with _benchmark_state_lease(sorted(HOSTS)):
                platform_profile.invalidate_physical_result_evidence(
                    sorted(HOSTS),
                    "benchmark results and retained raw evidence were cleared",
                )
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
                adapter = control.resolve_application(config)
                if adapter is None or not adapter.launchable:
                    return self._json({
                        "ok": False,
                        "error": (
                            "observe-only host-span applications cannot be registered in the "
                            "benchmark queue; run the owner-reviewed finite command and view its "
                            "finalized artifact"
                        ),
                    }, 400)
                repeats, samples = validate_benchmark_counts(
                    body.get("repeats", 1),
                    body.get("samples", BENCHMARK_DEFAULT_SAMPLES),
                )
                label = validate_benchmark_label(body.get("label", ""))
                if ("graphics_expected" in body
                        and type(body.get("graphics_expected")) is not bool):
                    return self._json({
                        "ok": False, "error": "graphics_expected must be a boolean",
                    }, 400)
                graphics_expected = body.get(
                    "graphics_expected", bool(config.get("graphical_desktop", True)))
                if graphics_expected != bool(config.get("graphical_desktop", True)):
                    return self._json({
                        "ok": False,
                        "error": "graphics_expected must match config.graphical_desktop",
                    }, 400)
                with _benchmark_state_lease([host_id]):
                    exp = BENCH.register(host_id, config, label,
                                         repeats, samples, graphics_expected)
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
                with _benchmark_state_lease([host_id]):
                    ok, err = BENCH.update(host_id, exp_id, label=label,
                                           repeats=repeats, samples=samples)
            except (TypeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)
        if action == "unregister":
            try:
                with _benchmark_state_lease([host_id]):
                    BENCH.unregister(host_id, int(body.get("id", 0)))
            except (TypeError, ValueError):
                return self._json({"ok": False, "error": "id must be an integer"}, 400)
            return self._json({"ok": True})
        if action == "clear_queue":
            with _benchmark_state_lease([host_id]):
                BENCH.clear_queue(host_id)
            return self._json({"ok": True})
        if action == "clear_results":
            with _benchmark_state_lease([host_id]):
                platform_profile.invalidate_physical_result_evidence(
                    [host_id],
                    "benchmark results and retained raw evidence were cleared",
                )
                BENCH.clear_results(host_id)
            return self._json({"ok": True})
        if action == "validate_source":
            ids = body.get("exp_ids")
            source = body.get("source")
            apply = body.get("apply", False)
            if (not isinstance(ids, list) or any(type(value) is not int for value in ids)):
                return self._json({
                    "ok": False, "error": "exp_ids must be an integer array",
                }, 400)
            if type(apply) is not bool:
                return self._json({"ok": False, "error": "apply must be a boolean"}, 400)
            if source is not None and source not in {"hsb", "v4l2"}:
                return self._json({
                    "ok": False, "error": "source must be hsb or v4l2",
                }, 400)
            try:
                with _benchmark_state_lease([host_id]) as leased:
                    profile = platform_profile.profiles().get(host_id)
                    if profile is None or profile.device_uuid != leased[host_id].device_uuid:
                        raise ValidationError(
                            "validated device identity changed while acquiring its lease")
                    evidence = BENCH.validate_physical_source(
                        host_id, ids, dict(profile.readiness or {}), source)
                    evidence["target_fingerprint_sha256"] = (
                        profile.target_fingerprint_sha256)
                    if not apply:
                        return self._json({
                            "ok": True, "applied": False,
                            "would_set": "physical_and_synthetic",
                            "evidence": evidence,
                        })
                    recorded = platform_profile.record_physical_source_validation(
                        host_id, profile.device_uuid, evidence)
            except (ValueError, ValidationError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            return self._json({
                "ok": True, "applied": True, "readiness": recorded,
                "metric_caveat": evidence.get("metric_caveat"),
            })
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
        if not TEST_MODE and not _valid_http_host(self.headers.get("Host")):
            return self._json({"ok": False, "error": "request Host is not this loopback server"}, 403)
        parsed = urllib.parse.urlsplit(self.path)
        if self.path in ("/", "/index.html"):
            return self._serve_page()
        if self.path == "/stream":
            return self._serve_stream()
        if parsed.path == "/api/catalog":
            return self._serve_catalog()
        if parsed.path == "/api/benchmark/status":
            return self._serve_benchmark_status(parsed.query)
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

    def _serve_benchmark_status(self, query):
        """Return bounded local driver state without touching a measurement target."""
        try:
            params = urllib.parse.parse_qs(
                query, keep_blank_values=True, strict_parsing=True
            )
        except ValueError as exc:
            return self._json({
                "ok": False, "error": f"invalid benchmark status query: {exc}"
            }, 400)
        unknown = sorted(set(params) - {"host_id"})
        if unknown:
            return self._json({
                "ok": False,
                "error": "unknown benchmark status query field(s): " + ", ".join(unknown),
            }, 400)
        values = params.get("host_id", [])
        if len(values) > 1:
            return self._json({
                "ok": False, "error": "host_id must be supplied at most once"
            }, 400)
        host_id = None
        if values:
            raw_host_id = values[0]
            if not re.fullmatch(r"[1-9][0-9]{0,2}", raw_host_id):
                return self._json({
                    "ok": False, "error": "host_id must be an integer from 1 through 255"
                }, 400)
            host_id = int(raw_host_id)
            if host_id > 255:
                return self._json({
                    "ok": False, "error": "host_id must be an integer from 1 through 255"
                }, 400)
            if host_id not in HOSTS:
                return self._json({
                    "ok": False, "error": f"unknown host {host_id}"
                }, 400)
        status = BENCH.status_snapshot(host_id)
        graphics = None
        if host_id is not None:
            with _lock:
                host_state = state[host_id]
                graphics = {
                    "enabled": host_state.get("graphics"),
                    "observed_at": host_state.get("graphics_observed_at"),
                    "source": host_state.get("graphics_observation_source"),
                }
            observed_at = graphics["observed_at"]
            age = (
                time.time() - observed_at
                if (not isinstance(observed_at, bool)
                    and isinstance(observed_at, (int, float))
                    and math.isfinite(observed_at))
                else None
            )
            graphics["fresh"] = bool(
                type(graphics["enabled"]) is bool
                and age is not None
                and 0 <= age <= collector.bench.GRAPHICS_OBSERVATION_MAX_AGE
                and graphics["source"] in collector.bench.GRAPHICS_ATTESTATION_SOURCES
            )
        return self._json({
            "ok": True,
            "schema": BENCHMARK_STATUS_SCHEMA,
            **status,
            "graphics": graphics,
        })

    def _logs(self, host_id, body):
        """Token-protected, bounded, explicit target log read.

        This is POST because even a response a hostile web origin cannot read would still spawn
        SSH on the measured target. It is manual and never part of the live stream.
        """
        lines = body.get("lines", 300)
        if type(lines) is not int or not 1 <= lines <= 2000:
            return self._json({
                "ok": False, "error": "lines must be an integer between 1 and 2000"
            }, 400)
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
        with _HOST_MUTATION_LEASE:
            if _benchmark_active():
                return self._json({"ok": False, "error":
                                   "a benchmark is capturing — the log is not read while measuring. "
                                   "Stop the run, or wait for it to finish."}, 409)
            try:
                with _device_operation_lease([host_id]) as expected:
                    profile = expected[host_id]
                    with _lock:
                        log_token = state[host_id].get("last_launch_log_token")
                        launch_error = (state[host_id].get("last_launch_diagnostic_error")
                                        or state[host_id].get("last_launch_error"))
                    text = control.ssh_logs(
                        profile.alias, lines, host_id,
                        profile.target_fingerprint_sha256 or "", log_token or "",
                        profile.results_dir)
            except ValidationError as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            with _lock:
                command = state[host_id].get("last_launch_command")
            if launch_error:
                text = _failed_launch_log(launch_error, text)
            return self._json({"ok": True, "text": text, "command": command})

    def _download_log(self, host_id):
        """Download the complete bounded log only after its application is no longer live."""
        if host_id not in HOSTS:
            return self._json({"ok": False, "error": f"unknown host {host_id}"}, 400)
        if _benchmark_active():
            return self._json({
                "ok": False,
                "error": "Wait for the benchmark to finish before downloading a device log.",
            }, 409)
        try:
            with _device_operation_lease([host_id]):
                with _lock:
                    launch_active = bool(state[host_id].get("dashboard_launch_active"))
                    token = state[host_id].get("last_launch_log_token")
                    command = state[host_id].get("last_launch_command")
                    launch_error = (state[host_id].get("last_launch_diagnostic_error")
                                    or state[host_id].get("last_launch_error"))
                if launch_active or collector.host_view(host_id).get("status") == "live":
                    return self._json({
                        "ok": False,
                        "error": (
                            "Stop the live run before downloading its full log. If it was just "
                            "stopped, wait a few seconds and try again."
                        ),
                    }, 409)
                if not re.fullmatch(r"[0-9a-f]{32}", str(token or "")):
                    return self._json({
                        "ok": False,
                        "error": "No dashboard-launched run log is available for this device.",
                    }, 404)
                outcome = collector.collect_runtime_log(host_id, token)
        except ValidationError as exc:
            return self._json({"ok": False, "error": str(exc)}, 409)
        runtime_bytes = outcome.get("data")
        if (not outcome.get("ok") or not isinstance(runtime_bytes, bytes) or not runtime_bytes) \
                and launch_error:
            read_error = "" if outcome.get("ok") else str(
                outcome.get("error") or "The complete device log is unavailable.")
            payload = _failed_launch_log(
                launch_error, read_error, command, downloadable=True).encode("utf-8")
            name = f"determinism-lab-host{host_id}-launch-{token}.log"
        elif not outcome.get("ok") or not isinstance(runtime_bytes, bytes) or not runtime_bytes:
            return self._json({
                "ok": False,
                "error": str(outcome.get("error") or
                             "The complete device log is empty or unavailable."),
            }, 404)
        else:
            payload = runtime_bytes
            name = f"determinism-lab-host{host_id}-run-{token}.log"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _serve_export(self, request):
        host_id = request.get("host_id")
        if host_id is not None and (type(host_id) is not int or not 1 <= host_id <= 255):
            return self._json({
                "ok": False, "error": "host_id must be an integer from 1 through 255"
            }, 400)
        fmt = request.get("fmt", "csv")
        if not isinstance(fmt, str):
            return self._json({
                "ok": False, "error": "download format must be CSV, JSON, or bundle ZIP"
            }, 400)
        try:
            if fmt == "bundle":
                if not BENCH.export_rows(host_id):
                    return self._json({
                        "ok": False,
                        "error": "There are no benchmark results to download yet.",
                    }, 409)
                body = BENCH.result_bundle(host_id)
                ctype, ext = "application/zip", "zip"
            elif fmt == "json":
                body = (json.dumps(BENCH.export_rows(host_id), indent=1) + "\n").encode()
                ctype, ext = "application/json", "json"
            elif fmt == "csv":
                body = BENCH.csv(host_id).encode()
                ctype, ext = "text/csv", "csv"
            else:
                return self._json({
                    "ok": False, "error": "download format must be CSV, JSON, or bundle ZIP"
                }, 400)
        except (OSError, ValueError) as exc:
            return self._json({"ok": False, "error": str(exc)}, 413)
        name = f"determinism-lab-benchmark{'-host' + str(host_id) if host_id else ''}.{ext}"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_page(self):
        body = (WEB_DIR / "index.html").read_bytes()
        try:
            catalog = load_catalog()["catalog"]
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return self._json({"ok": False, "error": f"catalog is invalid: {exc}"}, 500)
        # JSON is inserted as a JavaScript expression in an inline script. Escape the three HTML
        # delimiter characters even though the catalog validator already bounds every string; this
        # keeps a future descriptor from being able to terminate the script element.
        catalog_json = json.dumps(
            catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
        body = body.replace(b"__CATALOG_JSON__", catalog_json.encode("utf-8"))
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
    global HTTP_PORT, BENCH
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
    HTTP_PORT = args.http_port
    if args.registry is not None:
        platform_profile.REGISTRY_PATH = args.registry.resolve()
    # ``labctl dashboard`` seeds the path before import; direct ``server.py --registry`` cannot.
    # Rebind durable benchmark state after parsing so custom labs never share queues/results.
    BENCH = collector.configure_benchmark_store()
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
        print("[dashboard] no devices are registered yet; onboard one with an agent "
              "or add one from Settings")
    # One dashboard per controller user, across *all* registry paths. Quiet capture is coordinated
    # in-process; allowing a second dashboard with another registry to tail the same physical
    # target would silently perturb the first one's benchmark window.
    instance_lease = DeviceOperationLease(
        platform_profile.REGISTRY_PATH,
        ["dashboard-controller-instance"], timeout=0.05)
    try:
        instance_lease.__enter__()
    except ValidationError as exc:
        ap.error(f"another dashboard is already running for this controller user: {exc}")
    httpd = None
    try:
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler)
        except OSError as exc:
            ap.error(f"cannot bind 127.0.0.1:{args.http_port}: {exc}")

        # Watch whoever is in the registry, and KEEP watching whoever is in the registry. This
        # used to be a one-shot loop over `wanted`, which made "is this machine watched?" depend
        # on how it was registered rather than on whether it is. A host written by an older
        # dashboard was never picked up and therefore looked unreachable indefinitely.
        only = set(wanted) if args.hosts is not None else None
        for hid in wanted:
            collector.ensure_watched(hid)
        threading.Thread(target=collector.watch_registry, args=(only,), daemon=True).start()
        named = ", ".join(f"{h}:{platform_profile.profiles()[h].name}" for h in wanted)
        if named:
            print(f"[dashboard] pulling {named} via ssh tail"
                  f"{'' if args.hosts is not None else ' (all hosts in the registry)'}")
        else:
            print("[dashboard] SSH monitoring is idle until a device is registered")
        print(f"[dashboard] open http://127.0.0.1:{args.http_port}")
        httpd.serve_forever()
    finally:
        if httpd is not None:
            httpd.server_close()
        instance_lease.__exit__(None, None, None)


if __name__ == "__main__":
    # The tails belong to the collector but must be reaped by whoever owns the process, which is
    # this one. Killing the dashboard without this orphans an ssh per host and they keep
    # streaming from the devkits forever.
    collector.install_tail_reaping()
    main()
