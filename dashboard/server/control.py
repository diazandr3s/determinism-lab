"""Acting ON a device: starting and stopping the measurement app, and asking a box what it is.

The other half of talking to a machine. `collector` READS from devices continuously; this WRITES
to them, on request, and it is worth the separation because the two have opposite risk profiles:
a collector fault loses a chart, a control fault leaves a camera held open or an app running that
nobody meant to start.

Everything here interpolates into an ssh command line, so every value taken from a client is
coerced to a known-good literal rather than forwarded. That is not a general precaution -- the
dashboard's POST body is attacker-shaped by construction (it is JSON from a browser), and one
un-coerced field is a shell injection.
"""

import math
import ipaddress
import re
import secrets
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import platform_profile
from platform_profile import AI_MODELS, PROFILES, greenctx_split

MAX_LAUNCH_COMMAND_BYTES = 64 * 1024

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from labctl import catalog as descriptor_catalog  # noqa: E402
from labctl.service import (  # noqa: E402
    DeviceService, parse_runtime_integrity, runtime_integrity_command,
)
from labctl.request_schema import (  # noqa: E402
    RUN_REQUEST_FIELDS,
    application_contract,
    application_support_contract,
    canonicalize_run_request,
    resolve_application_id,
    validate_run_request as validate_shared_run_request,
)
from labctl.scheduling import (  # noqa: E402
    launcher_environment,
    requires_preempt_rt,
    scheduling_from_request,
)
from labctl.v4l2 import (  # noqa: E402
    MAX_V4L2_ENUMERATION_BYTES,
    MAX_V4L2_MODES,
    choose_capture_device as _choose_v4l2_capture_device,
    mode_dicts as _v4l2_mode_dicts,
    parse_v4l2_modes_by_node as _parse_v4l2_modes_by_node,
    supports_mode as _supports_v4l2_mode,
)

DEFAULT_AI_MODEL = descriptor_catalog.default_ai_model_id()


@dataclass(frozen=True)
class ApplicationAdapter:
    """Backend runner binding for one catalog ApplicationDescriptor."""
    application_id: str
    runner_adapter: str
    distributed: bool
    launchable: bool = True


_IMPLEMENTED_APPLICATIONS = {
    # Adding a catalog application requires one explicit backend binding. This fail-closed seam is
    # intentional: run_app.sh does not discover arbitrary binaries merely because a descriptor
    # names the generic systemd runner.
    "critical-path": ApplicationAdapter("critical-path", "systemd-container", False),
    "critical-path-distributed": ApplicationAdapter(
        "critical-path-distributed", "systemd-container-roles", True),
}


def _validated_application_adapters():
    descriptors = {row["id"]: row
                   for row in descriptor_catalog.canonical_catalog()["applications"]}
    stale = sorted(set(_IMPLEMENTED_APPLICATIONS) - set(descriptors))
    if stale:
        raise ValueError(f"application adapter/catalog mismatch; stale={stale}")
    adapters = dict(_IMPLEMENTED_APPLICATIONS)
    for app_id, descriptor in descriptors.items():
        if app_id in adapters:
            continue
        if descriptor.get("runner_adapter") != "host-span-artifact":
            raise ValueError(
                f"application adapter/catalog mismatch; no reviewed launcher for {app_id!r}"
            )
        adapters[app_id] = ApplicationAdapter(
            app_id, "host-span-artifact", False, launchable=False)
    for app_id, adapter in _IMPLEMENTED_APPLICATIONS.items():
        descriptor = descriptors[app_id]
        if (descriptor["runner_adapter"] != adapter.runner_adapter
                or descriptor_catalog.application_is_distributed(app_id) != adapter.distributed):
            raise ValueError(f"application adapter {app_id!r} conflicts with its catalog descriptor")
    return adapters


APPLICATION_ADAPTERS = _validated_application_adapters()

_APPLICATION_DESCRIPTORS = descriptor_catalog.canonical_catalog()["applications"]
APPLICATION_TOPOLOGIES, LEGACY_APPLICATION_IDS = application_contract(
    _APPLICATION_DESCRIPTORS,
    descriptor_catalog.default_application_id(),
)
APPLICATION_SUPPORT = application_support_contract(_APPLICATION_DESCRIPTORS)


def resolve_application(body):
    app_id = resolve_application_id(body, APPLICATION_TOPOLOGIES, LEGACY_APPLICATION_IDS)
    adapter = APPLICATION_ADAPTERS.get(app_id)
    return adapter


def validate_run_request(body, profile):
    return validate_shared_run_request(
        body,
        application_topologies=APPLICATION_TOPOLOGIES,
        legacy_application_ids=LEGACY_APPLICATION_IDS,
        application_support=APPLICATION_SUPPORT,
        ai_models=AI_MODELS,
        default_source=profile.source if profile else "roce",
    )

# OpenSSH destination grammar accepted by the controller. Configuration aliases, user@host,
# IPv4/IPv6 literals and scoped IPv6 are supported; whitespace, control characters and shell
# punctuation are not. Most importantly, an option-looking value can never occupy argv's host slot.
_SSH_TARGET = re.compile(r"[A-Za-z0-9_.:@%+\-\[\]]+")
_REMOTE_PATH = re.compile(r"[A-Za-z0-9_./~+\-]{1,512}")

# Command-local OpenSSH settings supplied to ``labctl dashboard``. Keep one argv builder for
# every dashboard subprocess; otherwise onboarding can succeed through an alternate config/key/
# port/jump host while the UI silently falls back to bare ``ssh`` and reports the same target
# unreachable. Values are argv elements, never shell text.
_SSH_BASE = ["ssh"]


def validate_ssh_target(alias):
    value = str(alias or "")
    if (not value or value.startswith("-") or len(value) > 255
            or not _SSH_TARGET.fullmatch(value)):
        raise ValueError("invalid SSH host or alias")
    return value


def validate_remote_path(path):
    value = str(path or "")
    if not _REMOTE_PATH.fullmatch(value):
        raise ValueError("invalid remote results path")
    return value


def target_fingerprint_guard(expected):
    """Shell prefix binding one remote command to the hardware onboarding verified."""
    value = str(expected or "")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("device has no valid bound target fingerprint")
    return (
        "machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } "
        "| tr -d '[:space:]'); "
        "product_uuid=$({ cat /sys/class/dmi/id/product_uuid 2>/dev/null || true; } "
        "| tr -d '[:space:]'); "
        "actual=$(printf 'machine-id=%s\\nproduct-uuid=%s\\n' \"$machine_id\" "
        "\"$product_uuid\" | sha256sum | cut -d' ' -f1); "
        f"[ -n \"$machine_id\" ] && [ \"$actual\" = \"{value}\" ] || "
        "{ echo 'target fingerprint mismatch; refusing remote operation' >&2; exit 42; }; "
    )


def configure_ssh(*, config_file=None, identity_file=None, port=None, proxy_jump=None):
    """Configure the process-wide OpenSSH argv used by control and collector paths."""
    global _SSH_BASE
    base = ["ssh"]
    if config_file is not None:
        base.extend(["-F", str(config_file)])
    if identity_file is not None:
        base.extend(["-i", str(identity_file)])
    if port is not None:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("SSH port must be between 1 and 65535")
        base.extend(["-p", str(port)])
    if proxy_jump is not None:
        base.extend(["-J", validate_ssh_target(proxy_jump)])
    _SSH_BASE = base
    _addr_cache.clear()


def ssh_argv(alias, *arguments):
    """Build the shared SSH argv after validating the destination."""
    return [*_SSH_BASE, *arguments, validate_ssh_target(alias)]


def _ssh(alias, *arguments):
    """Compatibility alias for the control module's existing call sites."""
    return ssh_argv(alias, *arguments)


_addr_cache = {}


def resolve_address(alias):
    """The real IP behind an ssh alias, or the alias itself if it is already an address.

    The registry stores WHAT YOU TYPED, which for the original three hosts is an ssh alias -- so
    Settings showed "IP: mini", which is not an IP and not what anyone wants to read. The address
    itself lives in ~/.ssh/config, and `ssh -G` is how you ask for it without connecting.

    Deliberately NOT written back to the registry. It is derived, it changes when the ssh config
    or DHCP changes, and one fewer place holding a management address on disk is worth having.

    Cached because it is a per-render lookup that cannot change while the process runs without
    someone editing ssh config, and shelling out per host per repaint would be silly.
    """
    if not alias:
        return ""
    try:
        alias = validate_ssh_target(alias)
    except ValueError:
        return ""
    if alias in _addr_cache:
        return _addr_cache[alias]
    host = alias.rsplit("@", 1)[-1]
    out = host
    try:
        p = subprocess.run(_ssh(alias, "-G"), capture_output=True, text=True, timeout=6)
        for line in p.stdout.splitlines():
            if line.startswith("hostname "):
                out = line.split(None, 1)[1].strip() or host
                break
    except (subprocess.SubprocessError, OSError):
        pass  # no ssh, or a malformed config: fall back to whatever was typed
    _addr_cache[alias] = out
    return out


def ssh_probe(alias):
    """Ask a machine for its platform facts and privacy-safe physical fingerprint."""
    try:
        alias = validate_ssh_target(alias)
    except ValueError as exc:
        return 1, {"error": str(exc)}
    result = DeviceService.probe(alias, ssh_argv)
    fields = dict(result.get("facts") or {})
    if not result.get("ok"):
        fields["error"] = str(result.get("error") or "SSH identity probe failed")
    return (0 if result.get("ok") else 1), fields


def inspect_runtime_integrity(alias, readiness, target_fingerprint_sha256):
    """Run the shared read-only launch guard and return structured evidence."""
    try:
        command = (
            target_fingerprint_guard(target_fingerprint_sha256)
            + runtime_integrity_command(readiness)
        )
    except ValueError as exc:
        return {
            "schema": "determinism-lab/runtime-integrity/v1", "ok": False,
            "components": {},
            "issues": [{"component": "readiness", "status": "incomplete"}],
            "error": str(exc),
        }
    try:
        proc = subprocess.run(
            _ssh(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8") + [command],
            capture_output=True, text=True, timeout=120,
        )
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return {"ok": False, "transport_error": str(exc)}
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or "runtime integrity check failed").strip()
        return {"ok": False, "transport_error": detail[-2000:]}
    try:
        return parse_runtime_integrity(proc.stdout)
    except ValueError as exc:
        return {"ok": False, "transport_error": str(exc)}


# What the bridge probe runs ON the device. Read-only, bounded, and it answers the two questions
# a re-cabling raises -- which bridge is on the other end, and is that bridge taking its clock
# from THIS host.
#
# THE ADDRESS IS ENUMERATED, NOT GUESSED. The bridge broadcasts an announcement carrying its own
# peer_ip, MAC, serial and sensor_number, so this needs no stored value, no ARP cache and no prior
# traffic -- which is what lets the address stop being something anybody types. An earlier version
# pinged candidates out of the neighbour table, which works only once something has already talked
# to the bridge, and that seed value was the entire reason there was an input box for it.
#
# Enumeration lives inside the hololink container (it is hololink's own protocol), hence `docker`.
# That needs no sudo -- the operator is in the docker group -- so the ONLY sudo below is pmc's.
#
# The interface is passed when we can name it (the HSB link is by definition the one ptp4l is
# bound to, read from /proc/<pid>/cmdline rather than `ps | grep`, which once matched its own
# command line). An empty string means "every interface", which is also correct and is what makes
# this work on a host whose PTP daemons are not running yet.
_BRIDGE_PROBE = r"""
set -u
pid=$(systemctl show hsb-ptp4l -p MainPID --value 2>/dev/null || true)
iface=""
if [ -n "${pid:-}" ] && [ "$pid" != "0" ] && [ -r "/proc/$pid/cmdline" ]; then
  iface=$(tr '\0' '\n' < "/proc/$pid/cmdline" | awk 'p=="-i"{print;exit}{p=$0}')
fi
echo "iface=$iface"
echo "ptp4l=$(systemctl is-active hsb-ptp4l 2>/dev/null || true)"
echo "phc2sys=$(systemctl is-active hsb-phc2sys 2>/dev/null || true)"

# Hardware presence and benchmark readiness are different questions. Resolve the fixed current
# tag to an immutable ID for this read-only discovery only, falling back to the registry-pinned
# image when the tag is absent or malformed. Launch and qualification continue to require the
# recorded image/application identities, so this cannot promote stale readiness.
discovery_image=$(docker image inspect --format '{{.Id}}' hololink-demo:2.7.0 2>/dev/null || true)
discovery_labels=$(docker image inspect --format \
  '{{with .Config.Labels}}{{index . "io.determinism-lab.image-schema"}}|{{index . "io.determinism-lab.source-revision"}}|{{index . "io.determinism-lab.gpu-mode"}}|{{index . "io.determinism-lab.cuda-arch"}}|{{index . "io.determinism-lab.hololink-tree-sha256"}}{{end}}' \
  hololink-demo:2.7.0 2>/dev/null || true)
if ! printf '%s\n' "$discovery_image" | grep -Eq '^sha256:[0-9a-f]{64}$' \
    || [ -z "$EXPECTED_IMAGE_LABELS" ] \
    || [ "$discovery_labels" != "$EXPECTED_IMAGE_LABELS" ]; then
  discovery_image="$IMAGE"
fi
echo "discovery_image_id=$discovery_image"

# Listen for the bridge's own announcement across the host, matching the authoritative labctl
# probe. The PTP interface above remains useful clock evidence, but a stale or transient daemon
# binding must not hide a bridge which is otherwise reachable.
docker run --rm --pull=never --net host "$discovery_image" python3 -c "
import hololink as hl, json
seen = []
def cb(md):
    d = dict(md)
    seen.append({k: d.get(k) for k in
                 (\"peer_ip\", \"mac_id\", \"serial_number\", \"board_description\",
                  \"sensor_number\")})
    return False
# Announcements are periodic and can be missed while the container/network namespace starts.
# Make two bounded listens before reporting absence; the outer dashboard loop applies a slower
# backoff after this cycle if neither attempt hears the bridge.
for _ in range(2):
    try:
        hl.Enumerator(\"\").enumerated(cb, hl.Timeout(8))
    except Exception:
        pass
    if seen:
        break
# Hololink metadata may contain extension-backed scalar objects. Convert those to text in the
# container, then retain the controller's strict IP/MAC/range/printability validation below.
print(\"enum=\" + json.dumps(seen[0] if seen else {}, default=str))
" 2>/dev/null | grep '^enum=' || echo "enum={}"

# Is the bridge slaving to US, right now? rx_Delay_Req only advances while something is asking
# this host for delay measurements. Sampled TWICE: a total is worthless here, because a counter
# left over from before a re-cable reads exactly like a healthy link.
a=$(sudo -n pmc -u -b 0 'GET PORT_STATS_NP' 2>/dev/null | awk '/rx_Delay_Req/{print $2}')
sleep 3
b=$(sudo -n pmc -u -b 0 'GET PORT_STATS_NP' 2>/dev/null | awk '/rx_Delay_Req/{print $2}')
echo "delay_req_a=${a:-}"
echo "delay_req_b=${b:-}"
echo "port_state=$(sudo -n pmc -u -b 0 'GET PORT_DATA_SET' 2>/dev/null \
                   | awk '/portState/{print $2}' || true)"
# Our own clock discipline. s2 means the servo is locked; anything else and the offset is moving.
echo "phc=$(sudo -n journalctl -u hsb-phc2sys -n 1 --no-pager -o cat 2>/dev/null | tail -1)"
"""


def ssh_probe_bridge(alias, stored_ip="", image_id="", target_fingerprint_sha256="",
                     image_identity=None):
    """What sensor bridge is cabled to this host, and does it take its clock from here?

    Read-only and never raises: a box that is off, has no linuxptp, or has no bridge returns what
    it could find and empty strings for the rest. An unknown answer is a legitimate state.

    `stored_ip` is NOT used to find the bridge -- enumeration does that from nothing. It is passed
    only so the caller can be told whether the address changed.

    Needs one passwordless `sudo`, for `pmc` alone: enumeration goes through docker, which needs
    none. pmc is a single query to the local ptp4l -- deliberately not `tcpdump`, which would want
    promiscuous capture and ~15 s to say less.

    Returns (rc, dict) like ssh_probe, plus derived fields:
        bridge_ip / bridge_mac / serial_number / board_description / sensor_number
                       what the bridge announced about itself
        serving        True  = the bridge is taking its clock from this host
                       False = it is not (so photon->memory here is measured against someone
                               else's clock, or against a free-running counter)
                       None  = could not tell (pmc unavailable, ptp4l down)
        delay_req_rate requests per second, the evidence behind `serving`
    """
    import json
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(image_id or "")):
        return 2, {"error": "bridge probe requires a verified immutable image identity"}
    identity = image_identity if isinstance(image_identity, dict) else {}
    label_values = [str(identity.get(key) or "") for key in (
        "schema", "source_revision", "gpu_mode", "cuda_arch", "hololink_tree_sha256",
    )]
    expected_labels = "|".join(label_values) if all(label_values) else ""
    if expected_labels and not re.fullmatch(
            r"v1\|[0-9a-f]{40}\|(igpu|dgpu)\|[0-9]{2,3}\|[0-9a-f]{64}",
            expected_labels):
        return 2, {"error": "bridge probe image provenance is invalid"}
    try:
        guard = target_fingerprint_guard(target_fingerprint_sha256)
        p = subprocess.run(
            _ssh(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6")
            + [guard + f"IMAGE={image_id} EXPECTED_IMAGE_LABELS={shlex.quote(expected_labels)} "
               + _BRIDGE_PROBE],
            capture_output=True, text=True, timeout=60)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return 1, {"error": f"{type(e).__name__}: {e}"}
    fields = {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition("=")
        if k:
            fields[k.strip()] = v.strip()

    # Unpack what the bridge said about itself into the same flat shape as the rest.
    try:
        enum = json.loads(fields.pop("enum", "{}")) or {}
        if not isinstance(enum, dict):
            raise ValueError("enumeration response is not an object")
    except (ValueError, TypeError):
        enum = {}

    def bounded_text(value, limit):
        if not isinstance(value, str) or len(value) > limit:
            return ""
        return value if all(32 <= ord(character) < 127 for character in value) else ""

    try:
        address = ipaddress.ip_address(enum.get("peer_ip"))
        bridge_ip = str(address) if address.version == 4 else ""
    except (ValueError, TypeError):
        bridge_ip = ""
    mac = bounded_text(enum.get("mac_id"), 32)
    if mac and not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac):
        mac = ""
    sensor_number = enum.get("sensor_number")
    if (type(sensor_number) is not int or not 0 <= sensor_number <= 7):
        sensor_number = None
    fields["bridge_ip"] = bridge_ip
    fields["bridge_mac"] = mac
    fields["serial_number"] = bounded_text(enum.get("serial_number"), 120)
    fields["board_description"] = bounded_text(enum.get("board_description"), 120)
    # The camera the bridge says this channel carries. expander_configuration selects which I2C
    # expander OUTPUT is enabled (1 -> OUTPUT_2, else OUTPUT_1), i.e. exactly "which camera port",
    # which is what sensor_number names. Evidence so far: the .2 channel enumerates sensor_number
    # 0 and expander 0 is what produces frames on it. One confirmed port, so this is offered as a
    # detected DEFAULT rather than treated as authoritative -- see the caller's write rule.
    fields["sensor_number"] = sensor_number
    fields["stored_ip"] = str(stored_ip or "")
    fields["iface"] = (
        fields.get("iface", "") if re.fullmatch(r"[A-Za-z0-9_.:@-]{0,64}",
                                                  fields.get("iface", "")) else ""
    )
    if fields.get("ptp4l") not in {"active", "inactive", "failed", "activating", "deactivating"}:
        fields["ptp4l"] = "unknown"

    # The sample window is 3 s in the script above; keep the two together.
    window_s = 3.0
    try:
        delta = int(fields.get("delay_req_b", "")) - int(fields.get("delay_req_a", ""))
        fields["delay_req_rate"] = round(delta / window_s, 2)
        fields["serving"] = delta > 0
    except (TypeError, ValueError):
        # pmc did not answer -- ptp4l down, sudo refused, or linuxptp not installed. "Unknown" is
        # a different answer from "no", and the UI must not present it as a failure of the bridge.
        fields["delay_req_rate"] = None
        fields["serving"] = None
    return p.returncode, fields


# What the camera probe runs ON the device. No sudo and no container: v4l2 is a kernel interface
# and every answer here is a read.
#
# Ships the RAW `--list-formats-ext` output back and parses it on this side. The parsing is the
# part with judgement in it -- "does this device support 1920x1080 MJPG at 30" is three nested
# facts -- and doing it in awk on the far end would make it untestable, which for a check whose
# whole job is to catch a silent misconfiguration is the wrong trade.
_CAMERA_PROBE = r"""
set -u
for d in /sys/class/video4linux/video*; do
  [ -e "$d/name" ] || continue
  echo "node=/dev/${d##*/}|$(cat "$d/name" 2>/dev/null)"
done
if command -v v4l2-ctl >/dev/null; then
  tmp=$(mktemp)
  trap 'rm -f "${tmp:-}"' EXIT
  for n in /dev/video*; do
    [ -c "$n" ] || continue
    if v4l2-ctl --device="$n" --list-formats-ext >"$tmp" 2>/dev/null; then
      echo "FMTS $n"
      cat "$tmp"
      echo "ENDFMTS"
    else
      echo "FMTFAIL $n"
    fi
  done
  rm -f "$tmp"
  tmp=
  echo "v4l2ctl=yes"
else
  echo "v4l2ctl=no"
fi
"""


def ssh_probe_camera(alias, want_device="", want_w=0, want_h=0, want_fmt="", want_fps=0,
                     target_fingerprint_sha256=""):
    """Which video node actually captures, and does it support the configured mode?

    Both questions have bitten this bench in principle and one of them is invisible:

    - a UVC camera exposes more than one /dev/videoN with the SAME name (the C615 gives video0 and
      video1, and only video0 captures), so "which device" cannot be answered by looking
    - MJPG at 1920x1080 runs at 30 fps on that camera and YUYV at the same size runs at 5. Picking
      the wrong one does not fail; it quietly makes the webcam the slowest thing in the pipeline,
      i.e. the front-end becomes what the lab is measuring.

    Returns (rc, dict) with `nodes`, an unambiguous `capture`, `card`, `modes`, and `supported` --
    True/False/None where None means v4l2-ctl was unavailable, enumeration was incomplete or
    ambiguous, and the question could not be answered safely.
    """
    try:
        guard = target_fingerprint_guard(target_fingerprint_sha256)
        p = subprocess.run(
            _ssh(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6")
            + [guard + _CAMERA_PROBE],
            capture_output=True, text=True, timeout=30)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return 1, {"error": f"{type(e).__name__}: {e}"}

    if len(p.stdout.encode("utf-8")) > MAX_V4L2_ENUMERATION_BYTES + 64 * 1024:
        return 1, {"error": "camera enumeration exceeded the bounded response limit"}
    if p.returncode != 0:
        return p.returncode, {"error": f"camera probe exited {p.returncode}"}

    nodes, failed_nodes = [], []
    have_tool = "v4l2ctl=yes" in p.stdout
    for line in p.stdout.splitlines():
        if line.startswith("node="):
            dev, _, name = line[5:].partition("|")
            if re.fullmatch(r"/dev/video[0-9]+", dev) and len(name) <= 120 \
                    and all(32 <= ord(character) < 127 for character in name):
                nodes.append({"device": dev, "name": name})
        elif line.startswith("FMTFAIL "):
            candidate = line[8:].strip()
            if re.fullmatch(r"/dev/video[0-9]+", candidate):
                failed_nodes.append(candidate)

    modes_by_node = _parse_v4l2_modes_by_node(p.stdout)
    capture_devices = sorted(device for device, modes in modes_by_node.items() if modes)
    capture = ""
    if not failed_nodes and have_tool:
        capture = _choose_v4l2_capture_device(modes_by_node, want_device or None)
        # Dashboard discovery chooses a useful deterministic default. Benchmark qualification is
        # still fail-closed in labctl and the USB settings gear can save any other capable node.
        if not capture and capture_devices:
            capture = capture_devices[0]

    modes = modes_by_node.get(capture, [])
    if len(modes) > MAX_V4L2_MODES:
        return 1, {"error": "camera mode enumeration exceeded the bounded mode limit"}
    supported = None
    if have_tool and capture and not failed_nodes:
        supported = _supports_v4l2_mode(modes, {
            "fourcc": want_fmt, "width": want_w, "height": want_h, "fps": want_fps,
        }) if (want_fmt and want_w and want_h and want_fps) else None
    card = next((n["name"] for n in nodes if n["device"] == capture), "")
    return p.returncode, {
        "nodes": nodes, "capture": capture, "card": card, "v4l2ctl": have_tool,
        "capture_devices": capture_devices,
        "failed_nodes": sorted(set(failed_nodes)),
        "incomplete": bool(failed_nodes),
        "ambiguous": False,
        # Sorted by pixels then rate, so the head of the list is the most capable mode -- what an
        # operator wants to see when the configured one is not available.
        "modes": _v4l2_mode_dicts(modes)[:12],
        "supported": supported,
    }


def launch(host_id, action, body, hosts, state, lock):
    """Start / restart / stop the measurement app on a host with a given configuration.

    Shared by the /control endpoint and the benchmark driver, deliberately: a benchmark point has
    to be launched by EXACTLY the same path a hand-driven run uses, or the table would be
    describing a configuration the dashboard cannot reproduce. `body` is the same dict the UI
    posts, which is also what a registered experiment stores -- so replaying an experiment is
    replaying a request.

    `hosts`, `state` and `lock` are passed in rather than imported from collector, so this module
    does not depend on the collector's module-level singletons -- which is what lets the benchmark
    driver and a test drive it without starting any ssh workers.
    """
    if type(host_id) is not int or not 1 <= host_id <= 255 or host_id not in hosts:
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "unknown or invalid host_id (expected 1..255)"}
    alias, rdir = hosts[host_id]
    try:
        alias = validate_ssh_target(alias)
        rdir = validate_remote_path(rdir)
    except ValueError as exc:
        return {"ok": False, "action": action, "host_id": host_id, "error": str(exc)}
    if action not in ("start", "restart", "stop"):
        return {"ok": False, "action": action, "host_id": host_id, "error": "unknown action"}
    profile = PROFILES.get(host_id)
    if profile is None or not re.fullmatch(
            r"[0-9a-f]{64}", str(profile.target_fingerprint_sha256 or "")):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "device has no bound target fingerprint; re-run labctl onboard"}
    script = rdir.rsplit("/", 1)[0] + "/scripts/run_app.sh"  # validated path alphabet above

    def execute_launcher(command, accepted):
        def failed(message):
            message = str(message or "remote launcher failed").strip()[-4000:]
            if action != "stop":
                with lock:
                    state[host_id]["last_launch_error"] = message
                    state[host_id]["last_launch_error_at"] = time.time()
                    state[host_id]["last_launch_diagnostic_error"] = message
            return {"ok": False, "action": action, "host_id": host_id, "error": message}

        # Preserve the exact remote application command for the on-demand Logs disclosure.  It is
        # controller-local state only (never written into a result artifact), bounded, and shown as
        # text rather than HTML.  Stop commands deliberately do not replace it: after a failed run,
        # the command the user needs to diagnose is the start/restart command, not cleanup.
        if action != "stop":
            if len(command.encode("utf-8")) > MAX_LAUNCH_COMMAND_BYTES:
                return failed("remote launcher command exceeds the controller safety bound")
            with lock:
                state[host_id]["last_launch_command"] = command
                state[host_id]["last_launch_log_token"] = run_log_token
                state[host_id]["last_launch_error"] = None
                state[host_id]["last_launch_error_at"] = None
                state[host_id]["last_launch_diagnostic_error"] = None

        try:
            proc = subprocess.Popen(
                _ssh(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8") + [command],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if hasattr(proc, "communicate"):
                # A cold HSB start resets the FPGA and waits for PTP before scheduler attestation
                # can prove the launched runtime.  Keep this above the launcher's bounded 120 s
                # physical-sidecar allowance; the benchmark driver separately owns its 300 s
                # cold-live deadline.
                stdout, stderr = proc.communicate(timeout=150)
                rc = int(getattr(proc, "returncode", 0) or 0)
                if rc:
                    result = failed(stderr or stdout or "remote launcher failed")
                    result["returncode"] = rc
                    return result
                accepted(stdout or "")
                return {"ok": True, "accepted": True, "action": action, "host_id": host_id,
                        "output": (stdout or "").strip()[-2000:]}
            accepted("")  # compatibility seam for injected test doubles
            return {"ok": True, "accepted": True, "action": action, "host_id": host_id}
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.communicate()
            except Exception:
                pass
            return failed("remote launcher did not return within 150 seconds")
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            return failed(f"{type(exc).__name__}: {exc}")

    if action == "stop":
        try:
            stop_adapter = resolve_application(body)
        except ValueError as exc:
            return {"ok": False, "action": action, "host_id": host_id, "error": str(exc)}
        if not stop_adapter.launchable:
            return {
                "ok": False, "action": action, "host_id": host_id,
                "error": (
                    "observe-only host-span applications are not controlled by the reference "
                    "launcher; stop them with the owner-reviewed application command"
                ),
            }
        # A stop never needs application configuration or readiness artifacts. Treat every nested
        # registry value as untrusted data by never reading/interpolating it into this shell
        # command; only validated fingerprint/path literals and a forced zero takeover approval
        # cross the boundary.
        command = (f"TARGET_FINGERPRINT_SHA256={profile.target_fingerprint_sha256} "
                   f"APPROVE_UNMARKED_TAKEOVER=0 bash {script} stop")

        def mark_stopped(output=""):
            with lock:
                state[host_id]["starting_requested_at"] = 0.0
                state[host_id]["dashboard_launch_active"] = False
                # Keep the attempted start command for diagnosis, but an explicit successful Stop
                # resolves the live failure state so the host returns to idle.
                state[host_id]["last_launch_error"] = None
                state[host_id]["last_launch_error_at"] = None
                observed = re.search(
                    r"^graphics_state=(active|inactive)$", output, re.MULTILINE)
                if observed:
                    state[host_id]["graphics"] = observed.group(1) == "active"
                    state[host_id]["graphics_observed_at"] = time.time()
                    state[host_id]["graphics_observation_source"] = "control_verified"

        return execute_launcher(command, mark_stopped)

    validation_error = validate_run_request(body, profile)
    if validation_error:
        return {"ok": False, "action": action, "host_id": host_id, "error": validation_error}
    body = canonicalize_run_request(body)
    adapter = resolve_application(body)
    if not adapter.launchable:
        return {
            "ok": False, "action": action, "host_id": host_id,
            "error": (
                "this custom application is observe-only: run its owner-reviewed finite command "
                "and publish a finalized determinism-lab/host-span/v1 artifact"
            ),
        }
    readiness = dict(profile.readiness or {})
    # Start/restart is the last safe point to detect external drift such as `docker image rm`.
    # This read-only check runs only after the dashboard has paused its workers and acquired the
    # idle device lease; it is never periodic and never runs inside fixed-sample capture.
    integrity = inspect_runtime_integrity(
        alias, readiness, profile.target_fingerprint_sha256)
    if integrity.get("transport_error"):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "Could not verify the managed runtime before launch: "
                + str(integrity["transport_error"])}
    if not integrity["ok"]:
        components = ", ".join(
            f"{item['component']} {item['status']}" for item in integrity["issues"])
        source_name = {"roce": "HSB", "v4l2": "USB camera", "sim": "simulated input"}.get(
            profile.source, profile.source)
        prompt = (
            f'Repair and requalify my existing {profile.name} Determinism Lab setup. '
            f'Preserve all benchmark results and use the saved {source_name} configuration. '
            "Inspect and preview first, then ask for any network-download approval you need."
        )
        return {
            "ok": False, "action": action, "host_id": host_id,
            "error": (
                f"Managed runtime repair required: {components}. The application was not "
                "launched. Repair and requalify this device before running measurements."
            ),
            "repair_required": True,
            "runtime_integrity": integrity,
            "repair_prompt": prompt,
            "manual_command": f"python3 -m labctl --json repair {host_id}",
        }
    image_id = str((readiness.get("image_identity") or {}).get("image_id") or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "device has no current immutable image identity"}
    load = bool(body.get("load", False))
    show_camera = bool(body.get("show_camera", False))
    show_depth = bool(body.get("show_depth", False))
    graphical_desktop = body.get("graphical_desktop", True)
    if show_depth:
        load = True  # depth map comes from the Depth Anything branch
    topology_key = "distributed" if adapter.distributed else "single_process"
    binary_sha = str((readiness.get("application_identities") or {}).get(topology_key) or "")
    deployment = readiness.get("deployment_identity") or {}
    deployment_sha = str(deployment.get("content_manifest_sha256") or "")
    git_revision = str(deployment.get("git_revision") or "")
    git_dirty = deployment.get("git_dirty")
    if action != "stop" and (
            not re.fullmatch(r"[0-9a-f]{64}", binary_sha)
            or not re.fullmatch(r"[0-9a-f]{64}", deployment_sha)
            or not re.fullmatch(r"[0-9a-f]{40}", git_revision)
            or not isinstance(git_dirty, bool)):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "current deployment/application identities are incomplete; re-onboard"}
    if action != "stop" and load and (profile is None or not profile.engines):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "AI workload requested but no engine target is ready for this device"}
    # Every field build is compiled and engine-qualified for CUDA ordinal 0. The old hidden
    # `gpu=igpu` request path was never represented in catalog/readiness and could select a GPU
    # whose clock evidence was unrelated to the launch.
    if body.get("gpu") not in (None, "", "default", "dgpu"):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "measurement GPU selection is fixed by the onboarded build profile"}
    gpu = 0
    clock_attestation = readiness.get("clock_lock_attestation") or {}
    clock_env = ""
    if readiness.get("clock_lock") == "ready":
        backend = str(clock_attestation.get("backend") or "")
        clock_profile = str(clock_attestation.get("profile") or "")
        clock_uuid = str(clock_attestation.get("gpu_uuid") or "")
        clock_index = clock_attestation.get("nvsmi_index")
        clock_sm = clock_attestation.get("target_sm_mhz")
        clock_mem = clock_attestation.get("target_mem_mhz")
        if (backend not in {"nvidia-smi", "devfreq"}
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", clock_profile)
                or not re.fullmatch(r"GPU-[A-Za-z0-9-]{8,128}", clock_uuid)
                or type(clock_index) is not int or not 0 <= clock_index <= 31
                or type(clock_sm) is not int or not 1 <= clock_sm <= 10000
                or (clock_mem is not None
                    and (type(clock_mem) is not int or not 1 <= clock_mem <= 100000))
                or clock_index != profile.nvsmi_index):
            return {"ok": False, "action": action, "host_id": host_id,
                    "error": "selected clock attestation is incomplete; re-onboard"}
        clock_env = (
            f" EXPECTED_CLOCK_BACKEND={backend} EXPECTED_CLOCK_INDEX={clock_index}"
            f" EXPECTED_CLOCK_UUID={clock_uuid} EXPECTED_CLOCK_PROFILE={clock_profile}"
            f" EXPECTED_CLOCK_SM_MHZ={clock_sm}"
            f" EXPECTED_CLOCK_MEM_MHZ={clock_mem if clock_mem is not None else '-'}"
        )
    # A "restart" means the FPGA is already up and PTP already converged, so skip the ~30-40 s
    # reset + re-convergence. A cold "start" does the full sequence.
    skip_reset = "1" if action == "restart" else ""
    # Determinism knobs -> run_app KNOBS -> --knobs. Sanitize to the known knob tokens (this
    # string is interpolated into the ssh command, so never forward raw client input).
    knobs = ",".join(k for k in str(body.get("knobs", "")).split(",")
                     if k in ("k1", "k2", "k3"))
    scheduling_roles = APPLICATION_SUPPORT[adapter.application_id]["scheduling_roles"]
    scheduling = scheduling_from_request(body, allowed_roles=scheduling_roles)
    if "k1" in knobs.split(",") or requires_preempt_rt(scheduling):
        with lock:
            rt_kernel = state[host_id].get("rt_kernel")
        if rt_kernel is not True:
            return {"ok": False, "action": action, "host_id": host_id,
                    "error": "FIFO, RR, and Deadline controls require a probed PREEMPT_RT kernel"}
    scheduling_env = launcher_environment(scheduling) if "scheduling" in body else {}
    scheduling_env_text = " ".join(
        f"{key}={value}" for key, value in sorted(scheduling_env.items()))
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
    if ai_size % 14 or not (294 <= ai_size <= 1400):
        ai_size = 714
    # Topology: 1 = the critical_path_distributed two-process build (critical + ai joined by
    # UCXX), empty = the single-process critical_path build. Coerced to a literal so nothing from
    # the client reaches the ssh command line.
    distributed = "1" if adapter.distributed else ""
    # MPS is host-level state (like gdm) but restart-gated, because clients bind to the MPS
    # server when their CUDA context is created -- the daemon must be up before the app starts.
    mps = "1" if body.get("mps") else ""
    hsb_env = ""
    if profile and profile.hsb_ip is not None:
        hsb_env = f" HOLOLINK_IP={profile.hsb_ip} EXPANDER={profile.expander}"
    # Model choice is explicit even when ENGINE points at a custom filename: the native sidecar
    # records scientific model identity independently from the file path. Request validation has
    # already rejected values outside the catalog, and the fallback covers older clients that do
    # not yet send the catalog default.
    ai_model = str(body.get("ai_model", "") or DEFAULT_AI_MODEL)
    if ai_model not in AI_MODELS:
        ai_model = DEFAULT_AI_MODEL
    engine_env = ""
    engines = profile.engines if profile else {}
    engine_identity = (readiness.get("engine_identities") or {}).get(ai_model) or {}
    selected_engine = str(engines.get(ai_model, "")) if engines else ""
    if action != "stop" and load and (
            not str(engine_identity.get("path") or "").startswith("/work/models/")
            or selected_engine != str(engine_identity.get("path") or "")
            or not re.fullmatch(
                r"[0-9a-f]{64}", str(engine_identity.get("engine_sha256") or ""))):
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "current AI engine identity is incomplete; re-onboard"}
    if selected_engine:
        engine_env = f" ENGINE={selected_engine}"
    # INGEST SETTINGS come from the request (`body`) first, falling back to the registry.
    #
    # Both halves of that order matter. The registry holds each host's DEFAULT -- what it is
    # cabled to and the ingest it was left on -- so a machine comes back the way you left it and
    # a page reload changes nothing. The request holds what a registered experiment CAPTURED, so
    # a point recorded three days ago replays as recorded even if the host has been changed
    # since. Storage and sweepability are not in tension; they are these two lines.
    #
    # Truly per-machine cabling (device node, bridge address, I2C expander) is deliberately NOT
    # overridable here. Those describe the physical wiring, and letting a stale saved experiment
    # dictate them would mean replaying a run against hardware that has since moved.
    def setting(key, fallback, allowed=None, lo=None, hi=None, number=False):
        v = body.get(key, None)
        if v is None or v == "":
            return fallback
        if allowed is not None:
            return v if v in allowed else fallback
        if lo is None:
            return v          # a free string (validated by the caller's own regex)
        try:
            v = float(v) if number else int(v)
        except (TypeError, ValueError):
            return fallback
        if number and not math.isfinite(v):
            return fallback
        v = max(lo, min(hi, v))
        return int(v) if number and v.is_integer() else v

    # WHICH FRONT-END. Captured by an experiment like every other ingest setting, and this is the
    # one where getting it wrong is silent rather than loud.
    #
    # It used to come from the registry only. So: register a point with Source = Simulated, later
    # switch that host to the sensor bridge, press Start Experiment -- and the point measured the
    # BRIDGE while its label, its config column and its exported row all said synthetic. Every
    # other setting was captured, which is precisely why this one was easy to miss: the machinery
    # to do it right was already there and source was the single value not going through it.
    #
    # A wrong value here is a failed launch rather than a wrong number, so an unrecognised source
    # falls back to the registry instead of being interpolated into the command line.
    source = setting("source", profile.source if profile else "roce",
                     allowed=("roce", "v4l2", "sim"))

    video_env = ""
    if source == "v4l2" and profile:
        dev = str(profile.video_device or "/dev/video0")
        if not re.fullmatch(r"/dev/video\d+", dev):
            dev = "/dev/video0"
        fmt = str(setting("video_format", profile.video_format or "MJPG"))
        if not re.fullmatch(r"[A-Za-z0-9]{1,4}", fmt):
            fmt = "MJPG"
        source_evidence = (profile.readiness or {}).get("source_evidence") or {}
        v4l2_evidence = source_evidence.get("v4l2") or {}
        endpoint_fingerprint = v4l2_evidence.get("endpoint_fingerprint_sha256")
        if (v4l2_evidence.get("detection_status") != "detected"
                or not re.fullmatch(r"[0-9a-f]{64}", str(endpoint_fingerprint or ""))):
            return {
                "ok": False, "action": action, "host_id": host_id,
                "error": (
                    "V4L2 launch requires a current privacy-safe endpoint fingerprint; "
                    "run labctl probe --source v4l2 --record --apply"
                ),
            }
        width = setting("video_width", profile.video_width, lo=32, hi=7680)
        height = setting("video_height", profile.video_height, lo=32, hi=4320)
        fps = setting("video_fps", profile.video_fps, lo=1, hi=480, number=True)
        raw_modes = v4l2_evidence.get("modes")
        parsed_modes = []
        if isinstance(raw_modes, list) and 1 <= len(raw_modes) <= MAX_V4L2_MODES:
            for mode in raw_modes:
                if not isinstance(mode, dict) or set(mode) != {
                        "fourcc", "width", "height", "fps"}:
                    parsed_modes = []
                    break
                mode_fps = mode.get("fps")
                if (not isinstance(mode.get("fourcc"), str)
                        or type(mode.get("width")) is not int
                        or type(mode.get("height")) is not int
                        or isinstance(mode_fps, bool)
                        or not isinstance(mode_fps, (int, float))
                        or not math.isfinite(float(mode_fps))):
                    parsed_modes = []
                    break
                parsed_modes.append((
                    mode["fourcc"], mode["width"], mode["height"], float(mode_fps)))
        if (v4l2_evidence.get("enumeration_complete") is not True
                or not _supports_v4l2_mode(parsed_modes, {
                    "fourcc": fmt, "width": width, "height": height, "fps": fps,
                })):
            return {
                "ok": False, "action": action, "host_id": host_id,
                "error": (
                    "requested V4L2 mode is not in the current complete enumeration; "
                    "record that exact mode with labctl probe --source v4l2"
                ),
            }
        video_env = (
            f" VIDEO_DEVICE={dev}"
            f" VIDEO_WIDTH={width}"
            f" VIDEO_HEIGHT={height}"
            f" VIDEO_FORMAT={fmt}"
            f" V4L2_ENDPOINT_FINGERPRINT_SHA256={endpoint_fingerprint}"
            f" VIDEO_FPS={fps}")
    # Synthetic front-end: the UI may override the transport and the payload size per run, because
    # those are the two things anyone using this source actually wants to sweep. Everything else
    # comes from the registry. Both are coerced to literals -- this string is interpolated into an
    # ssh command line, so nothing from the client reaches it raw.
    # The sensor bridge's ingest. `auto` resolves on the device to the fastest it can actually do
    # now, which is why it is the default and why cabling an RDMA NIC needs no rebuild. CoE is
    # selectable but never automatic: on this bench the bridge has never emitted a CoE frame.
    hsb_transport_env = ""
    if source == "roce":
        source_evidence = (profile.readiness or {}).get("source_evidence") or {}
        hsb_evidence = source_evidence.get("hsb") or {}
        if hsb_evidence.get("detection_status") != "detected":
            return {
                "ok": False, "action": action, "host_id": host_id,
                "error": (
                    "HSB launch requires a current explicit detection; "
                    "run labctl probe --source hsb --record --apply"
                ),
            }
        # Falls back to the STORED value, not to a hardcoded "auto". It used to be the literal,
        # which meant the host's saved choice was unreachable from here: whatever you had saved,
        # a Run that did not name a transport got auto.
        t = setting("transport", (profile.hsb_transport if profile else "auto"),
                    allowed=("auto", "roce", "sockets", "coe"))
        if t != "auto":
            hsb_transport_env += f" TRANSPORT={t}"
        # SENSOR IMAGE CONTROLS. Staged and captured like the transport beside them, so two points
        # can differ by gain alone -- and so a registered experiment records the gain it ran at
        # rather than inheriting whatever the room needs today.
        requested_gain = body.get("digital_gain", body.get("hsb_digital_gain"))
        try:
            dg = (setting("digital_gain", profile.hsb_digital_gain, lo=0, hi=255)
                  if requested_gain is None else max(0, min(255, int(requested_gain))))
        except (TypeError, ValueError):
            dg = profile.hsb_digital_gain
        hsb_transport_env += f" DIGITAL_GAIN={dg}"
        for key, attr, env in (("exposure", "hsb_exposure", "EXPOSURE"),
                               ("analog_gain", "hsb_analog_gain", "ANALOG_GAIN")):
            v = setting(key, getattr(profile, attr), lo=-1, hi=65535)
            # -1 means "leave the sensor mode's default", which run_app.sh expresses by not
            # passing the flag at all -- so an empty env var, not a literal -1.
            if int(v) >= 0:
                hsb_transport_env += f" {env}={int(v)}"

    sim_env = ""
    if source == "sim":
        sim_transport = setting("sim_transport", profile.sim_transport,
                             allowed=("memory", "pcie", "udp", "tcp"))
        try:
            requested_sim_bytes = body.get("sim_bytes")
            sim_bytes = int(profile.sim_bytes if requested_sim_bytes in (None, "")
                            else requested_sim_bytes)
        except (TypeError, ValueError):
            sim_bytes = 0
        # Floor at one 64x64 frame, ceiling at 256 MB. The ceiling is not arbitrary politeness:
        # the generator pins a host buffer of this size, and an unbounded value from a browser
        # would be an out-of-memory kill on the device rather than a rejected request.
        sim_bytes = max(0, min(268435456, sim_bytes))
        sim_env = (f" SIM_TRANSPORT={sim_transport}"
                   f" SIM_WIDTH={setting('sim_width', profile.sim_width, lo=64, hi=16384)}"
                   f" SIM_HEIGHT={setting('sim_height', profile.sim_height, lo=64, hi=16384)}"
                   f" SIM_FPS={setting('sim_fps', profile.sim_fps, lo=1, hi=1000, number=True)}"
                   # 0 is meaningful here (send the whole frame in one piece), so the floor is 0
                   # rather than 1. The ceiling is the largest a single UDP datagram can carry.
                   f" SIM_CHUNK={setting('sim_chunk', profile.sim_chunk, lo=0, hi=65467)}")
        if sim_bytes:
            sim_env += f" SIM_BYTES={sim_bytes}"
    device_uuid = profile.device_uuid if profile else ""
    # Name the measured device whenever the host has more than one GPU. The launcher will not guess
    # between two discrete GPUs -- the distributed roles and MPS both refuse rather than measure an
    # arbitrary one -- and it must NOT be handed a UUID on a single-GPU host, where an integrated
    # part is selected through CDI, which rejects a UUID device id outright. So the live inventory
    # decides whether to pin at all, and the platform's reviewed nvsmi_index decides which device.
    # That index is an nvidia-smi ordinal, never the CUDA ordinal the app runs on.
    gpu_pin_env = ""
    inventory = [g for g in (state[host_id].get("gpus") or []) if isinstance(g, dict)]
    if len(inventory) > 1:
        measured = next(
            (g for g in inventory if g.get("index") == profile.nvsmi_index), None)
        pinned = str((measured or {}).get("uuid") or "")
        if not re.fullmatch(r"GPU-[A-Za-z0-9-]{8,128}", pinned):
            return {"ok": False, "action": action, "host_id": host_id,
                    "error": (f"this device reports {len(inventory)} GPUs but index "
                              f"{profile.nvsmi_index} is not among them; re-probe the device")}
        gpu_pin_env = f" DGPU_UUID={pinned} MPS_GPU_UUID={pinned}"
    run_log_token = secrets.token_hex(16)
    env = (f"SOURCE={source} HOST_ID={host_id} DEVICE_UUID={device_uuid} "
           "APPROVE_UNMARKED_TAKEOVER=0 "
           f"TARGET_FINGERPRINT_SHA256={profile.target_fingerprint_sha256} "
           f"IMAGE={image_id or 'hololink-demo:2.7.0'} "
           f"EXPECTED_IMAGE_ID={image_id} EXPECTED_BINARY_SHA256={binary_sha} "
           f"EXPECTED_CONTENT_MANIFEST_SHA256={deployment_sha} "
           f"EXPECTED_GIT_REVISION={git_revision} "
           f"EXPECTED_GIT_DIRTY={1 if git_dirty else 0} "
           f"EXPECTED_ENGINE_SHA256={str(engine_identity.get('engine_sha256') or '')} "
           f"APPLICATION_ID={adapter.application_id} GPU={gpu} "
           f"SKIP_RESET={skip_reset} KNOBS={knobs} KERNEL={kernel} BODIES={bodies} "
           f"AI_SIZE={ai_size} AI_MODEL={ai_model} "
           f"{scheduling_env_text} "
           f"DISTRIBUTED={distributed} MPS={mps} "
           f"RUN_LOG_TOKEN={run_log_token} APP_LOG={rdir}/logs/run-{run_log_token}.log "
           f"GRAPHICAL_DESKTOP={1 if graphical_desktop else 0}") + clock_env + hsb_env + engine_env \
        + video_env + sim_env + hsb_transport_env + gpu_pin_env
    # Green-context split: the slider request wins, otherwise use the platform default.  Do not
    # claim here that a geometrically valid split will activate; the device runtime is the
    # authority and its rejection is returned as a failed run with the command and log available.
    split = greenctx_split(host_id)
    if "k3" in knobs.split(",") and not split:
        return {"ok": False, "action": action, "host_id": host_id,
                "error": "K3 is unavailable on this unqualified device"}
    if split:
        crit_sms, load_sms = split
        total = crit_sms + load_sms
        if kernel == "nbody" and profile.nbody_critical_sms:
            crit_sms, load_sms = greenctx_split(host_id, profile.nbody_critical_sms)
        try:
            req = int(body.get("critical_sms") or 0)
        except (TypeError, ValueError):
            req = 0
        if req > 0:
            requested_split = greenctx_split(host_id, req)
            if req >= total or not requested_split or requested_split[0] != req:
                return {"ok": False, "action": action, "host_id": host_id,
                        "error": f"K3 split {req}/{total - req} is outside the platform range"}
            crit_sms, load_sms = requested_split
        env += f" CRITICAL_SMS={crit_sms} LOAD_SMS={load_sms}"
    if action == "stop":
        cmd = f"{env} bash {script} stop"
    else:
        flags = " ".join(f for f, on in [("--load", load), ("--show-camera", show_camera),
                                         ("--show-depth", show_depth)] if on)
        cmd = f"{env} bash {script} start {flags}"

    def mark_accepted(output=""):
        with lock:
            state[host_id]["starting_requested_at"] = 0.0 if action == "stop" else time.time()
            if action != "stop":
                state[host_id]["dashboard_launch_active"] = True
                state[host_id]["distributed"] = bool(distributed)
                state[host_id]["application_id"] = adapter.application_id
                state[host_id]["runner_adapter"] = adapter.runner_adapter
                state[host_id]["mps"] = bool(mps)
                state[host_id]["ai_model"] = ai_model
                observed = re.search(
                    r"^graphics_state=(active|inactive)$", output, re.MULTILINE)
                if observed:
                    state[host_id]["graphics"] = observed.group(1) == "active"
                    state[host_id]["graphics_observed_at"] = time.time()
                    state[host_id]["graphics_observation_source"] = "control_verified"
    # Wait only for the launcher command to be accepted. `systemd-run` returns after creating the
    # remote unit; application readiness is still confirmed from a new effective sidecar/record.
    # This closes the old blind spot where ssh, sudo, Docker, or argument validation failed and the
    # endpoint nevertheless returned {ok:true}.
    return execute_launcher(cmd, mark_accepted)


# The app's plain-text log on the device, written by run_app.sh via the unit's StandardOutput.
# Not journald: see ssh_logs for the measured difference and why it matters here.
APP_LOG = "~/determinism-lab/results/app_host{host_id}.log"
APP_LOG_MAX_BYTES = 1024 * 1024


def ssh_logs(alias, lines=200, host_id=1, target_fingerprint_sha256="", log_token="",
             results_dir="~/determinism-lab/results"):
    """The measurement app's own output, read the cheap way.

    WHY A FILE AND NOT `journalctl`. Measured on an IGX Thor T7000:

        journalctl -u critical-path -n 200    0.18 s wall, 0.06 s CPU
        journalctl -u critical-path -n 2000   0.46 s wall, 0.31 s CPU
        tail -n 200 on this file              below /usr/bin/time's resolution

    Same text. Journald has to decode a binary journal and a sudo is forked to do it, and that cost
    lands as a BURST of CPU and disk on the machine whose latency tail is the thing being measured
    -- which is the shape that shows up in p99 and max while barely moving the mean. `tail` on a
    plain file is a seek and a read, needs no sudo, and is not worth measuring.

    Read-only and never raises. A missing file is a legitimate state: it means this host has not
    been started since the launcher learned to write one.
    """
    n = max(50, min(5000, int(lines)))
    if log_token:
        if not re.fullmatch(r"[0-9a-f]{32}", str(log_token)):
            return "(invalid run-log identity)"
        try:
            result_root = validate_remote_path(results_dir)
        except ValueError as exc:
            return f"({exc})"
        path = f"{result_root}/logs/run-{log_token}.log"
    else:
        path = APP_LOG.format(host_id=int(host_id))
    # `.prev` too when the current file is short: a crash on startup leaves almost nothing in the
    # new log and everything you want in the previous one, and that is exactly when someone opens
    # this. Cheap enough to always look.
    try:
        guard = target_fingerprint_guard(target_fingerprint_sha256)
    except ValueError as exc:
        return f"({exc})"
    # Bound by bytes as well as lines.  One corrupted or adversarially long line must not make a
    # loopback request allocate an unbounded response in the dashboard/browser.  The fixed path,
    # integer line count, and byte cap are controller-owned constants rather than remote input.
    tail_cmd = (f"bytes=$(tail -n {n} \"$log_file\" | wc -c); "
                f"if [ \"$bytes\" -gt {APP_LOG_MAX_BYTES} ]; then "
                f"echo '--- truncated to final {APP_LOG_MAX_BYTES} bytes ---'; fi; "
                f"tail -n {n} \"$log_file\" | tail -c {APP_LOG_MAX_BYTES}")
    previous = "false" if log_token else f"[ -f {path}.prev ]"
    cmd = (guard + f"if [ -s {path} ]; then log_file={path}; {tail_cmd}; "
           f"elif {previous}; then echo '--- previous run ---'; "
           f"log_file={path}.prev; {tail_cmd}; "
           f"else echo '(no log yet: this host has not been started since the launcher began "
           f"writing one, or its results directory was cleared)'; fi")
    try:
        p = subprocess.run(_ssh(alias, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8") + [cmd],
                           capture_output=True, text=True, timeout=25)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return f"({type(e).__name__} reading the log: {e})"
    output = p.stdout or ""
    # A second local bound defends against an SSH endpoint that does not execute the requested
    # command faithfully.  The remote bound is what avoids ordinary large transfers; this one
    # keeps the API/browser contract bounded even when the peer is faulty.
    encoded = output.encode("utf-8", errors="replace")
    if len(encoded) > APP_LOG_MAX_BYTES + 256:
        encoded = encoded[-APP_LOG_MAX_BYTES:]
        output = (f"--- response exceeded the local cap; final {APP_LOG_MAX_BYTES} bytes ---\n"
                  + encoded.decode("utf-8", errors="replace"))
    return output.strip() or "(empty)"
