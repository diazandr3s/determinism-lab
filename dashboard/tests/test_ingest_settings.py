"""Ingest dials are STAGED, not stored per host -- which is what makes them sweepable.

A registry value cannot be swept: there is one per host, and registering an experiment captures
the staged config, not the registry. So two experiments differing only by transport would be
impossible if transport lived beside the bridge address. These -- HSB transport, synthetic
transport and resolution, USB capture mode -- are settings; the cabling next to them in the same panel
(bridge address, camera port, /dev/videoN) stays in the registry, where one truth per host is right.

The launcher therefore reads them from `body` first and the registry second, and that order is
what this file pins.
"""
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp


def ready(engine_target, *, v4l2=False):
    readiness = {
        "status": "ready",
        "image_identity": {"image_id": "sha256:" + "c" * 64},
        "deployment_identity": {
            "content_manifest_sha256": "d" * 64,
            "git_revision": "a" * 40,
            "git_dirty": False,
        },
        "application_identities": {
            "single_process": "b" * 64,
            "distributed": "e" * 64,
        },
        "engine_identities": {
            model: {
                "path": f"/work/models/da3_{model}_{engine_target}.engine",
                "engine_sha256": "f" * 64,
            }
            for model in pp.AI_MODELS
        },
    }
    readiness["source_evidence"] = {
        "hsb": {
            "detection_status": "detected",
        },
    }
    if v4l2:
        readiness["source_evidence"].update({
            "v4l2": {
                "detection_status": "detected",
                "endpoint_fingerprint_sha256": "6" * 64,
                "enumeration_complete": True,
                "modes": [
                    {"fourcc": "MJPG", "width": 1920, "height": 1080, "fps": 30.0},
                    {"fourcc": "MJPG", "width": 1920, "height": 1080, "fps": 29.97},
                    {"fourcc": "YUYV", "width": 640, "height": 480, "fps": 5.0},
                ],
            },
        })
    return readiness


pp.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
pp.save_registry([
    pp.HostEntry(1, "Bridge", "fx-a", "igx-thor-t7000", "roce", "203.0.113.2", 0,
                 setup_complete=True, readiness=ready("dgpu"),
                 target_fingerprint_sha256="7" * 64),
    pp.HostEntry(2, "Webcam", "fx-b", "dgx-spark", "v4l2", setup_complete=True,
                 readiness=ready("gb10", v4l2=True), target_fingerprint_sha256="8" * 64),
    pp.HostEntry(3, "Sim", "fx-c", "dgx-spark", "sim", setup_complete=True,
                 readiness=ready("gb10"), target_fingerprint_sha256="9" * 64),
])

import control  # noqa: E402

control.inspect_runtime_integrity = lambda *_args, **_kwargs: {
    "ok": True, "components": {}, "issues": []}

bad = 0
sent = []


def check(cond, msg):
    global bad
    if not cond:
        print(f"  MISMATCH  {msg}")
        bad = 1


class _S:
    def __getattr__(self, n):
        return getattr(subprocess, n)

    @staticmethod
    def Popen(argv, **kw):
        sent.append(argv[-1])
        return type("P", (), {})()


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


control.subprocess = _S()
HOSTS = {1: ("fx-a", "~/r"), 2: ("fx-b", "~/r"), 3: ("fx-c", "~/r")}
STATE = {1: {}, 2: {}, 3: {}}


def go(hid, body):
    outcome = control.launch(hid, "start", body, HOSTS, STATE, _NoLock())
    if isinstance(outcome, dict) and not outcome.get("ok", True):
        return {"_ERROR": outcome.get("error")}
    return dict(kv.split("=", 1) for kv in sent[-1].split() if "=" in kv)


# Graphical Desktop is staged into the target launcher; it is never an immediate browser-only
# mutation. The default is the safe ON state, and viewers cannot be requested while it is OFF.
e = go(3, {})
check(e.get("GRAPHICAL_DESKTOP") == "1", "default launch must request Graphical Desktop ON")
e = go(3, {"graphical_desktop": False})
check(e.get("GRAPHICAL_DESKTOP") == "0", "staged desktop OFF must reach run_app")
e = go(3, {"graphical_desktop": False, "show_camera": True})
check("_ERROR" in e and "require Graphical Desktop ON" in e["_ERROR"],
      "viewer plus desktop OFF must fail before launch")
print("ok  Graphical Desktop is a staged, validated launcher field")

# The slider is a request surface: an exploratory Spark endpoint must reach the runtime rather
# than being rejected or silently changed by a controller-side allow-list.
e = go(3, {"knobs": "k3", "critical_sms": 44})
check((e.get("CRITICAL_SMS"), e.get("LOAD_SMS")) == ("44", "4"),
      f"Green Context slider request was not preserved: {e}")
check("CRITICAL_SMS=44 LOAD_SMS=4" in STATE[3].get("last_launch_command", ""),
      "the exact device launch command must be retained for Logs")
check(STATE[3].get("last_launch_command") == sent[-1],
      "Logs must retain the complete command exactly, without truncation or reconstruction")
for critical in (1, 7, 47):
    e = go(3, {"knobs": "k3", "critical_sms": critical})
    check((e.get("CRITICAL_SMS"), e.get("LOAD_SMS")) ==
          (str(critical), str(48 - critical)),
          f"exact Green Context request {critical}/48 was changed: {e}")
check("_ERROR" in go(3, {"knobs": "k3", "critical_sms": 48}),
      "a critical allocation equal to total SMs must be rejected")


class _Failing(_S):
    @staticmethod
    def Popen(argv, **kw):
        sent.append(argv[-1])
        return type("P", (), {
            "returncode": 1,
            "communicate": lambda self, timeout=None: ("", "green context activation failed"),
        })()


control.subprocess = _Failing()
failed = control.launch(3, "start", {"knobs": "k3", "critical_sms": 44},
                        HOSTS, STATE, _NoLock())
check(not failed.get("ok") and "activation failed" in failed.get("error", ""),
      f"runtime Green Context failure was not returned: {failed}")
check("activation failed" in (STATE[3].get("last_launch_error") or ""),
      "runtime launch failure must persist for the live failed status")
check("activation failed" in (STATE[3].get("last_launch_diagnostic_error") or ""),
      "runtime launch failure must remain available after Stop clears the live failed status")
check("CRITICAL_SMS=44 LOAD_SMS=4" in STATE[3].get("last_launch_command", ""),
      "failure must retain the exact attempted device command")
control.subprocess = _S()
stopped = control.launch(3, "stop", {}, HOSTS, STATE, _NoLock())
check(stopped.get("ok") and not STATE[3].get("last_launch_error"),
      f"successful Stop did not clear the live failure status: {stopped}")
check("activation failed" in (STATE[3].get("last_launch_diagnostic_error") or ""),
      "successful Stop must not erase the failed launch diagnostic from Logs")
print("ok  Green Context slider requests reach runtime and retain exact failure evidence")

# --- HSB transport: never exposed before, and `auto` must stay the default ----------------------
e = go(1, {"transport": "sockets"})
check(e.get("TRANSPORT") == "sockets", f"staged transport not passed: {e.get('TRANSPORT')}")
e = go(1, {})
check("TRANSPORT" not in e, "auto must pass NO transport -- the device resolves it at startup")
e = go(1, {"transport": "coe"})
check(e.get("TRANSPORT") == "coe", "CoE is selectable: that is how you retest it")
e = go(1, {"transport": "; rm -rf /"})
check("_ERROR" in e, "an unknown transport must be rejected, not interpolated")
print("ok  HSB transport stages, defaults to auto, and refuses anything else")

# --- USB capture mode: MJPG vs YUYV is a 6x frame-rate difference on the C615 -------------------
e = go(2, {"video_format": "YUYV", "video_width": 640, "video_height": 480, "video_fps": 5})
check((e.get("VIDEO_FORMAT"), e.get("VIDEO_WIDTH"), e.get("VIDEO_FPS")) == ("YUYV", "640", "5"),
      f"staged capture mode not passed: {e}")
check(e.get("VIDEO_DEVICE") == "/dev/video0",
      "the device node is CABLING and still comes from the registry")
e = go(2, {"video_format": "MJPG", "video_width": 1920, "video_height": 1080,
           "video_fps": 29.97})
check(e.get("VIDEO_FPS") == "29.97", f"fractional camera FPS was not preserved: {e}")
e = go(2, {"video_format": "; rm -rf /"})
check("_ERROR" in e, "a non-fourcc format must be rejected, not interpolated")
e = go(2, {})
check(e.get("VIDEO_FORMAT") == "MJPG" and e.get("VIDEO_WIDTH") == "1920",
      "with nothing staged, the registry is the fallback")
print("ok  USB capture mode stages; the device node stays cabling")

# --- synthetic transport and resolution --------------------------------------------------------
e = go(3, {"sim_transport": "udp", "sim_width": 1280, "sim_height": 720})
check((e.get("SIM_TRANSPORT"), e.get("SIM_WIDTH"), e.get("SIM_HEIGHT")) == ("udp", "1280", "720"),
      f"staged sim settings not passed: {e}")
e = go(3, {"sim_transport": "carrier-pigeon"})
check("_ERROR" in e, "an unknown sim transport must be rejected")
e = go(3, {"sim_width": 10 ** 9})
check("_ERROR" in e, "an out-of-range browser-supplied geometry must be rejected")
print("ok  synthetic transport and resolution stage, and bad values are rejected")

# --- the datagram size is an axis, and 0 is one of its values ----------------------------------
# 0 means "the whole frame in one send" -- the floor for a socket path, and the cleanest way to
# separate per-syscall overhead from per-byte cost. Every layer between the dropdown and the
# operator is somewhere a falsy-check would silently turn it back into the 8192 default.
e = go(3, {"sim_chunk": 1472})
check(e.get("SIM_CHUNK") == "1472", f"a staged chunk must be passed: {e.get('SIM_CHUNK')}")
e = go(3, {"sim_chunk": 0})
check(e.get("SIM_CHUNK") == "0", f"0 must survive as 0, not fall back: {e.get('SIM_CHUNK')}")
e = go(3, {})
check(e.get("SIM_CHUNK") == "8192", "with nothing staged, the registry default is used")
e = go(3, {"sim_chunk": 10 ** 9})
check("_ERROR" in e, "oversized datagram settings are rejected")
print("ok  the datagram size stages, validates, and treats 0 as a real value")

# --- and a host on one front-end carries none of the others' env -------------------------------
e = go(1, {})
check(not any(k.startswith(("VIDEO_", "SIM_")) for k in e), f"HSB host carried foreign env: {e}")
e = go(3, {})
check("TRANSPORT" not in e and not any(k.startswith("VIDEO_") for k in e),
      f"sim host carried foreign env: {e}")
print("ok  each front-end carries only its own dials")

# --- which GPU a multi-GPU device measures ------------------------------------------------------
# The launcher will not guess between two GPUs: the distributed roles and MPS both refuse rather
# than measure an arbitrary one, so nothing launches until this side names the device. It must
# equally NOT be handed a UUID on a single-GPU host, where an integrated part is selected through
# CDI, whose runtime rejects a UUID device id outright. The live inventory decides whether to pin;
# the platform's reviewed nvidia-smi index decides which device, and that is never the CUDA
# ordinal the app itself runs on.
IGPU_UUID = "GPU-11111111-1111-1111-1111-111111111111"
DGPU_UUID = "GPU-22222222-2222-2222-2222-222222222222"
STATE[1]["gpus"] = [{"index": 0, "uuid": IGPU_UUID, "name": "NVIDIA Thor"},
                    {"index": 1, "uuid": DGPU_UUID, "name": "NVIDIA RTX PRO 6000"}]
e = go(1, {})
check(e.get("DGPU_UUID") == DGPU_UUID,
      f"the T7000's reviewed measurement GPU was not pinned: {e.get('DGPU_UUID')}")
check(e.get("MPS_GPU_UUID") == DGPU_UUID,
      "MPS must bind the same device the application measures")
STATE[1]["gpus"] = [{"index": 0, "uuid": IGPU_UUID, "name": "NVIDIA Thor"},
                    {"index": 3, "uuid": DGPU_UUID, "name": "NVIDIA RTX PRO 6000"}]
e = go(1, {})
check("_ERROR" in e and "not among them" in e["_ERROR"],
      f"a device missing its measurement index must be refused, not launched on a guess: {e}")
STATE[1].pop("gpus", None)
STATE[3]["gpus"] = [{"index": 0, "uuid": DGPU_UUID, "name": "NVIDIA GB10"}]
e = go(3, {})
check("DGPU_UUID" not in e and "MPS_GPU_UUID" not in e,
      f"a single-GPU host must be sent no UUID at all: {e}")
STATE[3].pop("gpus", None)
print("ok  a multi-GPU device is told which GPU to measure, and a single-GPU one is not")

# --- pre-schema queue compatibility -------------------------------------------------------------
# Older dashboard releases persisted only the presentation aliases. Upgrading must translate
# those requests before launch; accepting them in validation while launching a different config
# would be worse than rejecting them.
STATE[3]["rt_kernel"] = True
e = go(3, {"rtos": True, "pin": False, "greenctx": False, "cam": True, "depth": True})
check(e.get("KNOBS") == "k1", f"legacy K1 alias was not canonicalized: {e}")
check("--show-camera" in sent[-1] and "--show-depth" in sent[-1] and "--load" in sent[-1],
      f"legacy viewer aliases did not reach the launcher: {sent[-1]}")
print("ok  legacy alias-only queue points replay through canonical launcher controls")

# --- model identity is independent from the engine filename ------------------------------------
e = go(3, {"load": True, "ai_model": "DA3-SMALL"})
check(e.get("AI_MODEL") == "DA3-SMALL", f"selected model identity missing: {e}")
check("DA3-SMALL" in e.get("ENGINE", ""), f"selected model engine does not agree: {e}")
e = go(3, {"load": True})
check(e.get("AI_MODEL") == "DA3-BASE", f"catalog default model was not explicit: {e}")
print("ok  AI model identity and engine selection stay in agreement")

# --- source is captured, not read from the registry at launch time -----------------------------
#
# The hazard this closes: register a point with Source = Simulated, later switch that host to the
# sensor bridge, press Start Experiment -- and the point measured the BRIDGE while its label, its
# config column and its exported row all said synthetic. Silently wrong.
e = go(1, {"source": "sim", "sim_transport": "udp"})
check(e.get("SOURCE") == "sim", f"a captured source must win over the registry: {e.get('SOURCE')}")
check(e.get("SIM_TRANSPORT") == "udp", "and it must select that source's own settings")
check("TRANSPORT" not in e, "a sim point must not carry the bridge's transport")
e = go(3, {"source": "roce", "transport": "sockets"})
check(e.get("SOURCE") == "roce" and e.get("TRANSPORT") == "sockets",
      f"the reverse direction too: {e}")
check(not any(k.startswith("SIM_") for k in e), "and none of the sim env")
e = go(1, {})
check(e.get("SOURCE") == "roce", "with nothing captured, the registry still decides")
e = go(1, {"source": "; rm -rf /"})
check("_ERROR" in e, "an unknown source is rejected rather than interpolated")
print("ok  an experiment replays the source it captured, whatever the host is set to now")

# --- the stored default is reachable from launch -------------------------------------------------
# `transport` used to fall back to the literal "auto", so a host's saved choice was unreachable:
# whatever you had saved, a Run that did not name a transport got auto.
pp.save_registry([
    pp.HostEntry(1, "Bridge", "fx-a", "igx-thor-t7000", "roce", "203.0.113.2", 0,
                 hsb_transport="sockets", setup_complete=True, readiness=ready("dgpu"),
                 target_fingerprint_sha256="7" * 64),
    pp.HostEntry(2, "Webcam", "fx-b", "dgx-spark", "v4l2", setup_complete=True,
                 readiness=ready("gb10", v4l2=True), target_fingerprint_sha256="8" * 64),
    pp.HostEntry(3, "Sim", "fx-c", "dgx-spark", "sim", setup_complete=True,
                 readiness=ready("gb10"), target_fingerprint_sha256="9" * 64),
])   # PROFILES is a live view over the registry, so this is visible immediately
e = go(1, {})
check(e.get("TRANSPORT") == "sockets",
      f"the host's SAVED transport must be used when none is captured: {e}")
e = go(1, {"transport": "roce"})
check(e.get("TRANSPORT") == "roce", "and a captured one still overrides it")
print("ok  a saved bridge transport survives, and a captured one still wins")

# --- sensor image controls stage and are captured, like the transport beside them ---------------
#
# Measured on the bench: the IMX274 digital gain register pairs up, so brightness is
# 2^floor(value/2) -- 0 and 1 are both unity, and the bring-up default of 4 is 4x the sensor floor.
# That is what made a lit scene blow out, and why this needed to be a control rather than a
# constant. See the benchmark skill's request contract.
e = go(1, {"digital_gain": 0})
check(e.get("DIGITAL_GAIN") == "0",
      f"0 is the sensor floor and a REAL choice, not 'unset': {e.get('DIGITAL_GAIN')}")
e = go(1, {})
check(e.get("DIGITAL_GAIN") == "4", f"with nothing staged the registry default applies: {e}")
e = go(1, {"digital_gain": 2})
check(e.get("DIGITAL_GAIN") == "2", "a staged gain reaches the launcher")

# Exposure and analog gain use -1 for "keep the sensor mode's default", which run_app.sh expresses
# by not passing the flag at all -- so -1 must produce NO env var rather than a literal -1.
e = go(1, {})
check("EXPOSURE" not in e and "ANALOG_GAIN" not in e,
      f"-1 must mean 'say nothing', not 'pass -1': {e}")
e = go(1, {"exposure": 200, "analog_gain": 12})
check(e.get("EXPOSURE") == "200" and e.get("ANALOG_GAIN") == "12", f"staged values pass: {e}")

# Sensor controls belong to the HSB path only.
e = go(3, {"digital_gain": 2})
check("DIGITAL_GAIN" not in e, f"a synthetic host carries no sensor env: {e}")
e = go(2, {"digital_gain": 2})
check("DIGITAL_GAIN" not in e, f"a webcam host carries no sensor env: {e}")
print("ok  sensor gain/exposure stage, default from the registry, and stay on the HSB path")

# --- the sensor's capabilities are described by the SERVER ---------------------------------------
# "gain 4 means x4" is a measured fact and lives in the reviewed table with its reasoning, not as
# numbers in a dropdown. The UI renders whatever this says, so a second sensor is an entry here.
spec = pp.SENSORS["imx274"]
opts = [v for v, _ in spec["digital_gain"]["options"]]
check(opts == [0, 2, 4], f"only the values that DO something are offered: {opts}")
check(all(v % 2 == 0 for v in opts),
      "odd values are identical to the even below them and must not be offered")
check(spec["exposure"].get("cli_only") and spec["analog_gain"].get("cli_only"),
      "exposure and analog gain are cli_only until someone measures useful values for them")
ui = pp.PROFILES[1].ui_dict()
check(ui["sensor"]["spec"]["digital_gain"]["options"] == spec["digital_gain"]["options"],
      "the options travel to the browser with the value")
print("ok  the sensor's controls are described server-side, not hardcoded in the UI")

print("\nall ingest-setting checks passed" if not bad else "\ningest-setting checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("ingest-setting checks failed")
