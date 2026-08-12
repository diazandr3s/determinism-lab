"""The Source row's server half: probing a sensor bridge, and editing cabling.

The probe answers two questions the host knows and nobody should have to type -- which bridge is
on the other end, and whether that bridge is taking its clock from THIS host. The second one took
a physical re-cable and two rounds of hand-run tcpdump to establish the first time, and getting it
wrong is not loud: photon->memory just quietly measures against somebody else's clock.

Four cases, because three of them look alike from a distance:

    serving=True    the bridge is slaving to us -- photon->memory here is real
    serving=False   it is not -- the number is measured against another clock, or a free counter
    serving=None    we could not tell (no pmc, no sudo, ptp4l down) -- a fact about our PROBE,
                    which must never be rendered as a fault of the bridge
    moved           the address changed, so the cable moved, so the camera channel is suspect

No device is touched: the registry goes to a temp file and the ssh call is stubbed with recorded
output shapes.
"""
import contextlib
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp

tmp = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
pp.REGISTRY_PATH = tmp
pp.save_registry([
    pp.HostEntry(1, "Fixture A", "fixture-a", "igx-thor-t7000", "roce", "203.0.113.9", 1,
                 setup_complete=True, target_fingerprint_sha256="9" * 64,
                 readiness={
                     "status": "ready",
                     "image_identity": {"image_id": "sha256:" + "c" * 64},
                     "deployment_identity": {
                         "content_manifest_sha256": "d" * 64,
                         "git_revision": "a" * 40, "git_dirty": False,
                     },
                     "application_identities": {
                         "single_process": "b" * 64, "distributed": "e" * 64,
                     },
                     "source_evidence": {
                         "hsb": {"detection_status": "detected"},
                     },
                 }),
])

import control  # noqa: E402
import server   # noqa: E402

bad = 0


def check(cond, msg):
    global bad
    if not cond:
        print(f"  MISMATCH  {msg}")
        bad = 1


class FakeSelf:
    def _json(self, obj, code=200):
        return code, obj


hosts = lambda body: server.Handler._hosts(FakeSelf(), body)  # noqa: E731


def stub_ssh(stdout, rc=0):
    """Replace the probe's ssh call with recorded output, in the exact shape the script emits."""
    class R:
        pass
    r = R()
    r.stdout, r.returncode = stdout, rc

    class _S:
        def __getattr__(self, n):
            return getattr(subprocess, n)

        @staticmethod
        def run(*a, **kw):
            return r
    control.subprocess = _S()


# The device-side script emits the bridge's own announcement as one JSON line. Enumeration, not
# ARP: the bridge broadcasts peer_ip/mac/serial/sensor_number, which is what lets the address stop
# being something anybody types.
PROBE = ('iface=enP4p3s0f1np1\nptp4l=active\nphc2sys=active\n'
         'enum={{"peer_ip": "{ip}", "mac_id": "00:00:5e:00:53:01", '
         '"serial_number": "fixture-serial-0001", "board_description": "hololink-lite", '
         '"sensor_number": {sn}}}\n'
         'delay_req_a={a}\ndelay_req_b={b}\nport_state=MASTER\n'
         'phc=... offset -12 s2 freq -6968\n')

import collector  # noqa: E402


def detect():
    """Run the SAME path the automatic detection uses; the button delegates to it."""
    collector.detect_bridge(1, "fixture-a")
    return dict(collector.state[1].get("bridge") or {})


# --- 1. the bridge is slaving to us -------------------------------------------------------------
stub_ssh(PROBE.format(ip="203.0.113.9", sn=1, a="1000", b="1006"))
b = detect()
check(b["status"] == "ok", f"detection should succeed: {b}")
check(b["serving"] is True, f"serving should be True: {b}")
check(b["rate"] == 2.0, f"rate should be (1006-1000)/3 = 2.0, got {b['rate']}")
check(b["moved"] is False, "the address did not change, so nothing moved")
check(b["board"] == "hololink-lite" and b["serial"] == "fixture-serial-0001",
      f"the bridge's own description should be carried through: {b}")
print("ok  a bridge slaving to this host reads as serving, with a rate")

# Discovery may use the current fixed tag only when every Determinism Lab provenance label agrees
# with the registry-pinned image. This lets a removed old immutable ID recover without allowing an
# unrelated image to execute merely because it owns the public tag.
captured_argv = []
identity = dict(pp.PROFILES[1].readiness["image_identity"])
identity.update({
    "schema": "v1", "source_revision": "a" * 40, "gpu_mode": "dgpu",
    "cuda_arch": "120", "hololink_tree_sha256": "d" * 64,
})
original_run = control.subprocess.run


def capture_run(argv, **kwargs):
    captured_argv.append(argv)
    return original_run(argv, **kwargs)


control.subprocess.run = capture_run
control.ssh_probe_bridge(
    "fixture-a", "203.0.113.9", "sha256:" + "c" * 64, "9" * 64, identity,
)
control.subprocess.run = original_run
remote_command = captured_argv[-1][-1]
expected_labels = "v1|" + "a" * 40 + "|dgpu|120|" + "d" * 64
check(expected_labels in remote_command and "EXPECTED_IMAGE_LABELS=" in remote_command,
      "bridge discovery must bind the current tag to complete expected provenance labels")
check("discovery_labels" in remote_command and 'discovery_image="$IMAGE"' in remote_command,
      "a mismatched or missing current tag must fall back to the pinned immutable image")
print("ok  current-tag bridge discovery is constrained by complete image provenance")

# --- 2. the bridge is NOT slaving to us ---------------------------------------------------------
# The counter is NON-ZERO but static: this is the case a total would call healthy, and it is
# exactly what a stale counter from before a re-cable looks like.
stub_ssh(PROBE.format(ip="203.0.113.9", sn=1, a="18711", b="18711"))
b = detect()
check(b["serving"] is False, f"a static counter must read as NOT serving: {b}")
check(b["rate"] == 0.0, "rate should be 0")
check(b["status"] == "ok", "the bridge WAS found; only its clock role is wrong")
print("ok  a large but static counter is not mistaken for a healthy link")

# --- 3. nothing announced itself ----------------------------------------------------------------
stub_ssh("iface=\nptp4l=inactive\nphc2sys=inactive\nenum={}\n"
         "delay_req_a=\ndelay_req_b=\nport_state=\nphc=\n")
b = detect()
check(b["status"] == "failed", f"no enumeration answer means detection failed: {b}")
check(b["serving"] is None, "and pmc could not tell either -- None, not False")
print("ok  'no bridge answered' is distinct from 'found, but not the clock source'")

# --- 4. the cable moved -------------------------------------------------------------------------
# The address is authoritative and is taken. The camera FOLLOWS it, because a moved cable means a
# different channel -- and that is the one that fails silently.
stub_ssh(PROBE.format(ip="203.0.113.2", sn=0, a="10", b="16"))
b = detect()
check(b["moved"] is True, f"a changed address must be flagged as moved: {b}")
check(b["previous_ip"] == "203.0.113.9", f"previous address wrong: {b['previous_ip']}")
check(pp.PROFILES[1].hsb_ip == "203.0.113.2", "the detected address must be auto-saved")
check(pp.PROFILES[1].expander == 0,
      f"a moved cable must take the camera with it, got {pp.PROFILES[1].expander}")
print("ok  a moved cable auto-saves the address and brings the camera with it")

# ...but a hand-set camera on a bench that has NOT been re-cabled is left alone. The sensor_number
# mapping is confirmed on one port so far, so a value someone chose deliberately outranks it.
hosts({"op": "update", "host_id": 1, "expander": 1})
stub_ssh(PROBE.format(ip="203.0.113.2", sn=0, a="10", b="16"))
b = detect()
check(b["moved"] is False, "same address, so nothing moved")
check(pp.PROFILES[1].expander == 1,
      "a deliberate camera setting must survive a detection that disagrees")
print("ok  detection does not overwrite a hand-set camera without evidence of a re-cable")

# --- 5. editing cabling by hand -----------------------------------------------------------------
code, out = hosts({"op": "update", "host_id": 1, "hsb_ip": "203.0.113.7"})
check(out["ok"] and pp.PROFILES[1].hsb_ip == "203.0.113.7", f"hsb_ip not saved: {out}")
code, out = hosts({"op": "update", "host_id": 1, "hsb_ip": "not-an-address"})
check(out["ok"] is False and pp.PROFILES[1].hsb_ip == "203.0.113.7",
      "a non-address must be refused AND leave the stored one intact")
code, out = hosts({"op": "update", "host_id": 1, "hsb_ip": "999.1.1.1"})
check(out["ok"] is False, "an out-of-range octet must be refused")
print("ok  the bridge address is validated, not truncated")

hosts({"op": "update", "host_id": 1, "expander": 0})
check(pp.PROFILES[1].expander == 0, "expander not saved")
hosts({"op": "update", "host_id": 1, "expander": "banana"})
check(pp.PROFILES[1].expander == 0, "a bad expander must leave the stored value alone")
print("ok  the camera channel is saved and survives garbage")

code, out = hosts({"op": "update", "host_id": 1, "source": "v4l2"})
check(pp.PROFILES[1].source == "v4l2", "source not saved")
hosts({"op": "update", "host_id": 1, "source": "webcam"})
check(pp.PROFILES[1].source == "v4l2", "an unknown front-end must not be stored")
print("ok  the front-end is validated against what the apps implement")

# Flipping the dropdown is not a cabling event. Re-probing on every flip costs a container start
# each time somebody looks around the UI, and the answer has not changed -- so the cache survives.
collector.state[1]["bridge"] = {"status": "ok", "ip": "203.0.113.2", "serving": True}
hosts({"op": "update", "host_id": 1, "source": "roce"})
hosts({"op": "update", "host_id": 1, "source": "v4l2"})
hosts({"op": "update", "host_id": 1, "source": "roce"})
check((collector.state[1].get("bridge") or {}).get("ip") == "203.0.113.2",
      "swapping the front-end must not discard a detection that is still true")
print("ok  changing the front-end does not re-run detection")

# What DOES re-arm it is the host going away: that is when a cable is actually likely to move.
hosts({"op": "update", "host_id": 1, "source": "roce"})
collector.maybe_detect_bridge(1, "fixture-a", reachable=False)
check(collector.state[1].get("bridge") is None, "a host going away must re-arm detection")
print("ok  a host going away re-arms detection for when it returns")

# A transient HSB miss is retried after a bounded delay without a dashboard restart.
collector.state[1]["bridge"] = {"status": "failed", "at": 1.0}
collector.HSB_DISCOVERY_RETRY_BASE_S = 0.0
collector.HSB_DISCOVERY_RETRY_MAX_S = 0.0
started = []
original_thread = collector.threading.Thread


class ImmediateThread:
    def __init__(self, target, daemon=False):
        self.target = target

    def start(self):
        started.append(True)
        self.target()


collector.threading.Thread = ImmediateThread
stub_ssh(PROBE.format(ip="203.0.113.2", sn=0, a="10", b="16"))
collector.maybe_detect_source(1, "fixture-a", reachable=True)
collector.threading.Thread = original_thread
check(started and collector.state[1]["bridge"]["status"] == "ok",
      f"a failed HSB detection should recover on a later poll: {collector.state[1]['bridge']}")
print("ok  transient HSB discovery failures recover without a dashboard restart")

# --- 6. the UI gets what it needs to draw the row -----------------------------------------------
d = pp.PROFILES[1].ui_dict()
check("hsb_ip" in d and "expander" in d and "source" in d,
      f"ui_dict must carry the cabling the Source row draws: {sorted(d)}")
print("ok  ui_dict carries the cabling fields")

# --- 7. the webcam half -------------------------------------------------------------------------
# Same two questions as the bridge, and the second is the one that hides a 6x frame-rate cliff:
# the C615 does 1920x1080 at 30 fps in MJPG and at 5 in YUYV, and picking wrong does not fail --
# it silently makes the webcam the slowest stage in a pipeline that exists to measure the GPU.
CAM = ("node=/dev/video0|HD Webcam C615\n"
       "node=/dev/video1|HD Webcam C615\n"
       "FMTS /dev/video0\n"
       "\t[0]: 'YUYV' (YUYV 4:2:2)\n"
       "\t\tSize: Discrete 1920x1080\n"
       "\t\t\tInterval: Discrete 0.200s (5.000 fps)\n"
       "\t[1]: 'MJPG' (Motion-JPEG, compressed)\n"
       "\t\tSize: Discrete 1920x1080\n"
       "\t\t\tInterval: Discrete 0.033s (30.000 fps)\n"
       "ENDFMTS\n"
       "FMTS /dev/video1\n"
       "ENDFMTS\n"
       "v4l2ctl=yes\n")

hosts({"op": "update", "host_id": 1, "source": "v4l2"})
stub_ssh(CAM)
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["device"] == "/dev/video0",
      f"video1 has no capture modes, so video0 is the capture node: {c['device']}")
check(c["supported"] is True, f"MJPG 1920x1080@30 is offered: {c}")
check(len(c["nodes"]) == 2, "both nodes are reported -- that they share a name is the point")
print("ok  the capture node is picked by which one enumerates modes, not by name")

CAM_MULTI = CAM.replace(
    "FMTS /dev/video1\nENDFMTS\n",
    "FMTS /dev/video1\n"
    "\t[0]: 'MJPG' (Motion-JPEG, compressed)\n"
    "\t\tSize: Discrete 1920x1080\n"
    "\t\t\tInterval: Discrete 0.033s (30.000 fps)\n"
    "ENDFMTS\n",
)
stored_device = pp.PROFILES[1].video_device
stub_ssh(CAM_MULTI)
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["status"] == "ok" and c["device"] == "/dev/video0",
      f"complete discovery should select the first capture-capable node: {c}")
check(c["capture_devices"] == ["/dev/video0", "/dev/video1"],
      f"both capture nodes must remain available to the settings gear: {c}")
check(pp.PROFILES[1].video_device == stored_device,
      "the deterministic first node should remain the saved dashboard default")
print("ok  complete discovery selects the first camera and preserves all manual choices")

hosts({"op": "update", "host_id": 1, "video_device": "/dev/video1"})
stub_ssh(CAM_MULTI)
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["status"] == "ok" and c["device"] == "/dev/video1",
      f"a saved camera choice must override the first-node default: {c}")
print("ok  the USB settings gear overrides the automatically selected first camera")

stub_ssh(CAM.replace("FMTS /dev/video1\nENDFMTS\n", "FMTFAIL /dev/video1\n"))
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["status"] == "incomplete" and c["device"] == "",
      f"one failed node must make dashboard enumeration incomplete: {c}")
check(c["failed_nodes"] == ["/dev/video1"],
      f"the failed node must remain visible: {c}")
print("ok  a partial dashboard enumeration cannot select or persist a camera")

hosts({"op": "update", "host_id": 1, "video_format": "YUYV"})
stub_ssh(CAM)
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["supported"] is False,
      "YUYV at 1920x1080 caps at 5 fps, so 30 is NOT supported -- the silent-fallback case")
check(c["modes"][0]["fourcc"] == "MJPG" and c["modes"][0]["fps"] == 30.0,
      f"the best mode should head the list: {c['modes'][:1]}")
print("ok  a mode the camera cannot do at the configured rate is caught")

hosts({"op": "update", "host_id": 1, "video_format": "MJPG", "video_fps": 30})
stub_ssh(CAM.replace("0.033s (30.000 fps)", "0.017s (60.000 fps)"))
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["supported"] is False,
      "an enumerated discrete 60-fps entry must not be treated as proof of 30 fps")
print("ok  a faster discrete V4L2 rate does not prove a requested slower rate")

stub_ssh("v4l2ctl=no\n")
collector.detect_camera(1, "fixture-a")
c = dict(collector.state[1].get("camera") or {})
check(c["status"] == "failed" and c["supported"] is None,
      f"no camera and no tool: failed, and the mode question unanswerable: {c}")
print("ok  a host with no capture device says so")

# The capture mode reaches the launcher rather than run_app.sh's built-in defaults.
sent = []


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _SubprocessCapturingPopen:
    def __getattr__(self, n):
        return getattr(subprocess, n)

    @staticmethod
    def Popen(argv, **kw):
        sent.append(argv)
        return type("P", (), {})()


control.subprocess = _SubprocessCapturingPopen()
control.inspect_runtime_integrity = lambda *_args, **_kwargs: {
    "ok": True, "components": {}, "issues": []}
hosts({"op": "update", "host_id": 1, "video_format": "MJPG", "video_width": 1280,
       "video_height": 720, "video_fps": 30})

# A launch is bound to the exact endpoint last selected by the typed probe. Dashboard camera
# enumeration is informational and must not manufacture this identity, so install the same
# privacy-safe readiness shape that an applied `labctl probe --source v4l2` records.
def bind_camera_endpoint(entries):
    entry = next(item for item in entries if item.host_id == 1)
    readiness = dict(entry.readiness or {})
    readiness["source_evidence"] = {
        "v4l2": {
            "detection_status": "detected",
            "endpoint_fingerprint_sha256": "6" * 64,
            "enumeration_complete": True,
            "modes": [
                {"fourcc": "MJPG", "width": 1280, "height": 720, "fps": 30.0},
            ],
        },
    }
    entry.readiness = readiness


pp.mutate_registry(bind_camera_endpoint)
control.launch(1, "start", {}, {1: ("fixture-a", "~/determinism-lab/results")},
               {1: {}}, _NoLock())
cmd = sent[-1][-1]
check("VIDEO_FORMAT=MJPG" in cmd and "VIDEO_WIDTH=1280" in cmd, f"VIDEO_* missing: {cmd}")
check("V4L2_ENDPOINT_FINGERPRINT_SHA256=" + "6" * 64 in cmd,
      f"endpoint fingerprint missing: {cmd}")
check("SIM_" not in cmd, "no unrelated env")
print("ok  the configured capture mode reaches the launcher")

hosts({"op": "update", "host_id": 1, "video_device": "; rm -rf /"})
check(pp.PROFILES[1].video_device == "/dev/video0",
      "a device path that is not /dev/videoN must be refused -- it reaches an ssh command line")
print("ok  the device path is validated")

# --- 8. probing and persisting are separate ------------------------------------------------------
# The automatic path has nobody to confirm anything, so it writes. Detect inside the config panel
# only fills the form -- otherwise it would enable a Save with nothing left to commit, which is
# what the panel now promises the green button means.
hosts({"op": "update", "host_id": 1, "source": "roce", "hsb_ip": "203.0.113.9", "expander": 1})
stub_ssh(PROBE.format(ip="203.0.113.2", sn=0, a="1", b="7"))
collector.state[1]["bridge"] = None
collector.detect_bridge(1, "fixture-a", persist=False)
check(pp.PROFILES[1].hsb_ip == "203.0.113.9",
      f"a hand-pressed Detect must NOT write; Save does: {pp.PROFILES[1].hsb_ip}")
check((collector.state[1].get("bridge") or {}).get("ip") == "203.0.113.2",
      "...but it must still update the row's glyph")
collector.state[1]["bridge"] = None
collector.detect_bridge(1, "fixture-a")
check(pp.PROFILES[1].hsb_ip == "203.0.113.2",
      "automatic detection still persists -- there is nobody there to press Save")
print("ok  hand-pressed Detect fills the form; automatic detection writes")

# Remote announcement fields are attacker-controlled. Invalid identity/display metadata must not
# reach the registry or an innerHTML tooltip, even when SSH and the probe command both succeed.
hosts({"op": "update", "host_id": 1, "hsb_ip": "203.0.113.9", "expander": 1})
stub_ssh(
    'iface=bad\" onmouseover=\"steal()\nptp4l=<script>\nphc2sys=active\n'
    'enum={"peer_ip":"not-an-ip","mac_id":"<img src=x>",'
    '"serial_number":"\\u0001bad","board_description":"<script>steal()</script>",'
    '"sensor_number":"0\\\" onmouseover=\\\"steal()"}\n'
    'delay_req_a=1\ndelay_req_b=7\nport_state=MASTER\nphc=ok\n'
)
collector.state[1]["bridge"] = None
collector.detect_bridge(1, "fixture-a")
hostile = collector.state[1]["bridge"]
check(hostile["status"] == "failed" and hostile["ip"] == "",
      f"invalid remote identity must fail closed: {hostile}")
check(pp.PROFILES[1].hsb_ip == "203.0.113.9" and pp.PROFILES[1].expander == 1,
      "invalid remote bridge metadata must not mutate the registry")
check(hostile["serial"] == "" and hostile["sensor_number"] is None
      and hostile["board"] == "<script>steal()</script>",
      f"invalid typed metadata must be discarded and bounded printable text retained: {hostile}")
print("ok  hostile bridge metadata is rejected before UI or registry persistence")

hosts({"op": "update", "host_id": 1, "source": "v4l2", "video_device": "/dev/video9"})
stub_ssh(CAM)
collector.detect_camera(1, "fixture-a", persist=False)
check(pp.PROFILES[1].video_device == "/dev/video9",
      "the same rule for the camera: Detect proposes, Save disposes")
collector.detect_camera(1, "fixture-a")
check(pp.PROFILES[1].video_device == "/dev/video0", "automatic camera detection persists")
print("ok  the same split holds for the camera")

# A probe result is a snapshot of the target coordinates held by its per-device lease. Registry
# reconciliation must complete before that lease is released; otherwise a settings save can commit
# newer coordinates in the gap and the stale probe can then overwrite them. Track the exact
# invariant for both physical-source detectors rather than relying on scheduler timing.
def reset_probe_targets(entries):
    entry = next(item for item in entries if item.host_id == 1)
    entry.hsb_ip = "203.0.113.9"
    entry.expander = 1
    entry.video_device = "/dev/video9"


pp.mutate_registry(reset_probe_targets)
original_target_lease = collector._target_operation_lease
original_mutate_registry = pp.mutate_registry
lease_state = {"depth": 0}
persist_depths = []


@contextlib.contextmanager
def tracked_target_lease(*args, **kwargs):
    with original_target_lease(*args, **kwargs) as profile:
        lease_state["depth"] += 1
        try:
            yield profile
        finally:
            lease_state["depth"] -= 1


def tracked_mutate_registry(callback):
    persist_depths.append(lease_state["depth"])
    return original_mutate_registry(callback)


collector._target_operation_lease = tracked_target_lease
pp.mutate_registry = tracked_mutate_registry
try:
    stub_ssh(PROBE.format(ip="203.0.113.2", sn=0, a="1", b="7"))
    collector.detect_bridge(1, "fixture-a")
    stub_ssh(CAM)
    collector.detect_camera(1, "fixture-a")
finally:
    collector._target_operation_lease = original_target_lease
    pp.mutate_registry = original_mutate_registry

check(persist_depths == [1, 1],
      f"bridge and camera reconciliation must run before lease release: {persist_depths}")
check(lease_state["depth"] == 0, "the tracked target lease must always be released")
print("ok  physical-source probe reconciliation remains inside the target lease")

print("\nall bridge-probe checks passed" if not bad else "\nbridge-probe checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("bridge-probe checks failed")
