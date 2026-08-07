"""Is everything the UI lets you change actually SAVED?

This exists because the answer used to be "mostly, in an uneven way nobody could see":

  simulated transport + resolution  ->  had a registry field, and a Save that wrote it
  USB capture mode                  ->  had a registry field, and NOTHING that ever wrote it
  sensor-bridge transport           ->  had no field at all; reset to `auto` on every page load

Two of the three silently reverted, and the failure is invisible: the selector shows what you
picked, the run uses something else, and the number that comes back is real but answers a
different question. That is worse than an error.

The rule this file pins is one sentence: EVERY per-host setting the UI can change must survive a
round trip through registry.json, and must come back out of a fresh read. Anything added to the
Source panels later is expected to be added here too -- the list below is deliberately explicit
rather than derived from the dataclass, because a derived list would grow a new field silently and
this file's whole job is to notice that.
"""
import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp  # noqa: E402

pp.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"

bad = 0


def check(cond, msg):
    global bad
    if not cond:
        print(f"FAIL {msg}")
        bad = 1
    return cond


# Every per-host setting reachable from the UI, and a NON-DEFAULT value for it. Non-default
# matters: a test that saves the default cannot tell "persisted correctly" from "never written,
# and the default happened to match".
SETTINGS = {
    "source": "sim",
    "source_preference": "synthetic",
    "hsb_ip": "203.0.113.9",
    "expander": 1,
    "hsb_transport": "sockets",
    "video_device": "/dev/video2",
    "video_format": "YUYV",
    "video_width": 640,
    "video_height": 480,
    "video_fps": 5,
    "sim_transport": "udp",
    "sim_width": 1280,
    "sim_height": 720,
    "sim_bytes": 4096,
    "sim_fps": 24,
    # 0 is a real choice here (whole frame in one send), which is exactly why a non-zero
    # non-default is used above and the zero case is checked separately below.
    "sim_chunk": 1472,
    "name": "renamed",
    "family": "dgx-spark",
}

entry = pp.HostEntry(1, "Bench", "fx-a", "igx-thor-t7000")
for k, v in SETTINGS.items():
    check(hasattr(entry, k), f"HostEntry has no field '{k}' -- the UI can set something that has "
                             f"nowhere to live, so it reverts on reload")
    setattr(entry, k, v)
pp.save_registry([entry])

# A FRESH read, not the object we just wrote. Persistence means it survived the file.
back = {e.host_id: e for e in pp.load_registry()}[1]
for k, v in SETTINGS.items():
    got = getattr(back, k, None)
    check(got == v, f"'{k}' did not survive the round trip: wrote {v!r}, read {got!r}")
print(f"ok  all {len(SETTINGS)} per-host settings survive a write/read cycle")

# And they must reach the BROWSER, or the panel cannot show what was saved and will happily
# re-offer a default the host is not on.
ui = pp.PROFILES[1].ui_dict()
flat = json.dumps(ui)
for k in ("hsb_ip", "expander", "hsb_transport"):
    check(k in ui, f"'{k}' is stored but never sent to the UI: {sorted(ui)}")
check(ui.get("hsb_transport") == "sockets", f"the saved bridge transport must be served: {ui}")
check(ui.get("video", {}).get("format") == "YUYV", f"the saved capture mode must be served: {ui}")
check(ui.get("sim", {}).get("transport") == "udp", f"the saved sim transport must be served: {ui}")
check("203.0.113.9" in flat, "the bridge address must reach the panel that edits it")
print("ok  every saved setting is served back to the browser")

# ZERO must survive as zero. sim_chunk = 0 means "send the whole frame in one piece", and every
# layer between the dropdown and the operator is a place where a falsy-check (`or`, `||`) would
# turn that choice back into the 8192 default without anything looking wrong.
zero = pp.HostEntry(2, "Sim", "fx-b", "dgx-spark", "sim", sim_chunk=0)
pp.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "zero.json"
pp.save_registry([zero])
z = {e.host_id: e for e in pp.load_registry()}[2]
check(z.sim_chunk == 0, f"sim_chunk=0 must survive as 0, got {z.sim_chunk!r}")
check(pp.PROFILES[2].ui_dict()["sim"]["chunk"] == 0,
      "and must reach the browser as 0, not be replaced by the default")
print("ok  a zero chunk survives every layer (it means 'one piece', not 'unset')")

# A registry written before any of these fields existed must still load. The file on the bench is
# older than most of them, and a KeyError here is a dashboard that will not start.
old = pathlib.Path(tempfile.mkdtemp()) / "old.json"
old.write_text(json.dumps([{"host_id": 1, "name": "Old", "alias": "fx-a",
                            "family": "igx-thor-t7000", "source": "roce"}]))
pp.REGISTRY_PATH = old
e = {x.host_id: x for x in pp.load_registry()}[1]
check(e.hsb_transport == "auto", f"a missing hsb_transport must default to auto, got {e.hsb_transport!r}")
check(e.sim_transport == "memory", "a missing sim_transport must default to memory")
check(e.video_format == "MJPG", "a missing video_format must default to MJPG")
check(e.source_preference == "auto",
      f"a missing source_preference must default to auto, got {e.source_preference!r}")
print("ok  a registry written before these fields existed still loads, with defaults")

# --- the two `source` vocabularies are NOT the same, and must not be confused ------------------
#
# The registry stores what a host is CONFIGURED for; the stream also carries what the running app
# reports RECEIVING, and they use different words for the same three paths:
#
#     configured (registry)   roce    v4l2    sim
#     observed (records)      roce    usb     sim        (also "linux" for the sockets receiver)
#
# They overlap on two values out of four, which is exactly enough to make a mix-up look correct on
# the bench you happen to test. Feeding an observed name back in as a setting yields "usb", which
# the launcher rejects and silently replaces with the registry value -- so the symptom is not an
# error, it is an experiment that quietly measured something else.
CONFIGURED = {"roce", "v4l2", "sim"}
OBSERVED = {"roce", "usb", "sim", "linux", "coe"}
check(CONFIGURED != OBSERVED, "these vocabularies are distinct by construction")
check("usb" not in CONFIGURED, "'usb' is an observed receiver, never a stored source")
check("v4l2" not in OBSERVED, "'v4l2' is a stored source, never an observed receiver")
for s in CONFIGURED:
    e = pp.HostEntry(9, "x", "fx-x", "dgx-spark", s)
    check(e.source == s, f"'{s}' must be storable as a source")
print("ok  configured-source and observed-receiver names are kept apart")

print("\nall persistence checks passed" if not bad else "\npersistence checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("persistence checks failed")
