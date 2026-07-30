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
                 setup_complete=True),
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


PROBE = ("iface=enP4p3s0f1np1\nptp4l=active\nphc2sys=active\n"
         "bridge_ip={ip}\nbridge_mac=00:00:5e:00:53:01\n"
         "delay_req_a={a}\ndelay_req_b={b}\nport_state=MASTER\nphc=... offset -12 s2 freq -6968\n")

# --- 1. the bridge is slaving to us -------------------------------------------------------------
stub_ssh(PROBE.format(ip="203.0.113.9", a="1000", b="1006"))
code, out = hosts({"op": "probe_bridge", "host_id": 1})
check(out["ok"], f"probe rejected: {out}")
check(out["probe"]["serving"] is True, f"serving should be True: {out['probe']}")
check(out["probe"]["delay_req_rate"] == 2.0,
      f"rate should be (1006-1000)/3 = 2.0, got {out['probe']['delay_req_rate']}")
check(out["moved"] is False, "the address did not change, so nothing moved")
print("ok  a bridge slaving to this host reads as serving, with a rate")

# --- 2. the bridge is NOT slaving to us ---------------------------------------------------------
# The counter is NON-ZERO but static: this is the case a total would call healthy, and it is
# exactly what a stale counter from before a re-cable looks like.
stub_ssh(PROBE.format(ip="203.0.113.9", a="18711", b="18711"))
code, out = hosts({"op": "probe_bridge", "host_id": 1})
check(out["probe"]["serving"] is False,
      f"a static counter must read as NOT serving: {out['probe']}")
check(out["probe"]["delay_req_rate"] == 0.0, "rate should be 0")
print("ok  a large but static counter is not mistaken for a healthy link")

# --- 3. we could not tell -----------------------------------------------------------------------
stub_ssh("iface=\nptp4l=inactive\nphc2sys=inactive\nbridge_ip=\nbridge_mac=\n"
         "delay_req_a=\ndelay_req_b=\nport_state=\nphc=\n")
code, out = hosts({"op": "probe_bridge", "host_id": 1})
check(out["probe"]["serving"] is None,
      f"no pmc answer must be None, not False: {out['probe']}")
check(out["probe"]["delay_req_rate"] is None, "rate should be None, not 0")
print("ok  'could not tell' is distinct from 'not serving'")

# --- 4. the cable moved -------------------------------------------------------------------------
stub_ssh(PROBE.format(ip="203.0.113.2", a="10", b="16"))
code, out = hosts({"op": "probe_bridge", "host_id": 1})
check(out["moved"] is True, f"a changed address must be flagged as moved: {out}")
check(out["previous_ip"] == "203.0.113.9", f"previous address wrong: {out['previous_ip']}")
check(pp.PROFILES[1].hsb_ip == "203.0.113.2", "the detected address must be auto-saved")
check(pp.PROFILES[1].expander == 1,
      "the expander must NOT be changed by a probe -- it cannot be known, only flagged")
print("ok  a moved cable auto-saves the address and leaves the camera channel alone (flagged)")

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

# --- 6. the UI gets what it needs to draw the row -----------------------------------------------
d = pp.PROFILES[1].ui_dict()
check("hsb_ip" in d and "expander" in d and "source" in d,
      f"ui_dict must carry the cabling the Source row draws: {sorted(d)}")
print("ok  ui_dict carries the cabling fields")

print("\nall bridge-probe checks passed" if not bad else "\nbridge-probe checks FAILED")
sys.exit(bad)
