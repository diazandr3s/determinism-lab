"""Setting a device's front-end to `sim`, end to end through /hosts and out to run_app.sh.

Three things have to line up and none of them raises when they do not:

  1. /hosts op=update must ACCEPT the front-end and the two sim settings, and REJECT nonsense --
     a bad value reaching run_app.sh as SOURCE=<garbage> falls through to the sensor-bridge
     branch, i.e. the host tries to bring up a bridge that is not attached
  2. control.launch must put SIM_* on the ssh command line, and only for a sim host
  3. the payload size a browser can post has to be rejected outside its safe range, because the
     generator pins a host buffer and a silent clamp makes requested/effective configuration lie

No device is touched: the registry is redirected to a temp file and the ssh call is stubbed.
"""
import json
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp


def ready(engine_target):
    return {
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
        "selected_source": "hsb",
        "source_evidence": {
            "selected": "hsb",
            "hsb": {"detection_status": "detected", "smoke_status": "not_tested"},
            "synthetic": {"smoke_status": "not_tested"},
        },
        "qualification_scope": "none",
        "validated_sources": [],
    }


# Redirect the registry BEFORE anything reads it, so this never touches the real lab.
tmp = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
pp.REGISTRY_PATH = tmp
# Fixture values, deliberately not resembling any real machine: this file is in a public repo and
# a plausible-looking address in a test is how one ends up quoted as real.
pp.save_registry([
    pp.HostEntry(1, "Fixture A", "fixture-a", "igx-thor-t7000", "roce", "203.0.113.1", 1,
                 setup_complete=True, readiness=ready("dgpu"),
                 target_fingerprint_sha256="8" * 64),
    pp.HostEntry(2, "Fixture B", "fixture-b", "dgx-spark", "sim", setup_complete=True,
                 readiness=ready("gb10"), target_fingerprint_sha256="9" * 64),
])

import control  # noqa: E402

control.inspect_runtime_integrity = lambda *_args, **_kwargs: {
    "ok": True, "components": {}, "issues": []}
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

# --- 1. the front-end is validated, not truncated ----------------------------------------------
code, out = hosts({"op": "update", "host_id": 1, "source": "sim"})
check(out["ok"], f"update source=sim rejected: {out}")
check(pp.PROFILES[1].source == "sim", "source not persisted")
check(out.get("profile", {}).get("source") == "sim",
      "update should hand back the resolved profile so the UI can repaint without a stream tick")
print("ok  a valid front-end is accepted and echoed back resolved")

hosts({"op": "update", "host_id": 1, "source": "webcam"})   # not a thing
check(pp.PROFILES[1].source == "sim", "an invalid front-end must leave the stored one alone")
hosts({"op": "update", "host_id": 1, "sim_transport": "carrier-pigeon"})
check(pp.PROFILES[1].sim_transport == "memory", "an invalid transport must leave the stored one")
print("ok  nonsense is rejected without losing the stored value")

# --- 2. unsafe payload sizes are rejected rather than silently changed --------------------------
for bad_size in (10 ** 12, -5, "not a number"):
    code, out = hosts({"op": "update", "host_id": 1, "sim_bytes": bad_size})
    check(code == 400 and not out.get("ok"), f"unsafe sim_bytes must be rejected: {bad_size!r}")
    check(pp.PROFILES[1].sim_bytes == 0, "a rejected payload size must leave the stored value alone")
print("ok  unsafe payload sizes are rejected without changing the stored value")

# --- 3. the launcher gets SIM_*, and only where it means something -----------------------------
sent = []


def fake_popen(argv, **kw):
    sent.append(argv)

    class P:
        pass
    return P()


# Swap only Popen; everything else is the real module, so a member this test forgot about does not
# turn into an AttributeError three lines into the thing being tested.
class _FakeSubprocess:
    def __getattr__(self, name):
        return getattr(subprocess, name)

    Popen = staticmethod(fake_popen)


control.subprocess = _FakeSubprocess()

hosts({"op": "update", "host_id": 1, "source": "sim", "sim_transport": "udp",
       "sim_bytes": 4 * 1024 * 1024})
state = {1: {}, 2: {}}


class NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


control.launch(1, "start", {"load": True}, {1: ("fixture-a", "~/determinism-lab/results")},
               state, NoLock())
cmd = sent[-1][-1]
check("SOURCE=sim" in cmd, f"SOURCE=sim missing: {cmd}")
check("SIM_TRANSPORT=udp" in cmd, f"SIM_TRANSPORT missing: {cmd}")
check("SIM_BYTES=4194304" in cmd, f"SIM_BYTES missing: {cmd}")
print("ok  a sim host launches with its transport and payload size")

# A per-run override from the UI wins over the registry, because the transport is the axis anyone
# using this source actually wants to sweep.
control.launch(1, "start", {"sim_transport": "tcp"},
               {1: ("fixture-a", "~/determinism-lab/results")}, state, NoLock())
check("SIM_TRANSPORT=tcp" in sent[-1][-1], f"per-run transport override ignored: {sent[-1][-1]}")
# A bad staged value is rejected. Falling back would make the sidecar/config column disagree with
# what ran, which is worse than a visible launch error.
hosts({"op": "update", "host_id": 1, "sim_transport": "pcie"})
before = len(sent)
outcome = control.launch(1, "start", {"sim_transport": "smoke-signals"},
                         {1: ("fixture-a", "~/determinism-lab/results")}, state, NoLock())
check(not outcome["ok"] and len(sent) == before,
      f"a bad per-run transport must fail before SSH: {outcome}")
print("ok  a per-run transport override applies, and nonsense is rejected")

# A host with a real front-end must carry no SIM_* at all -- an unused env var here is a claim
# that this machine is being simulated, which is exactly the thing that must never be ambiguous.
code, out = hosts({"op": "update", "host_id": 1, "source": "roce"})
check(code == 200 and out.get("ok"), f"switching back to a real front-end failed: {out}")
check(pp.PROFILES[1].source == "roce" and control.PROFILES[1].source == "roce",
      "the updated real front-end must be visible to the launcher")
outcome = control.launch(
    1, "start", {}, {1: ("fixture-a", "~/determinism-lab/results")}, state, NoLock())
check(outcome.get("ok"), f"real front-end launch was rejected: {outcome}")
check("SIM_" not in sent[-1][-1], f"a real front-end must not carry SIM_*: {sent[-1][-1]}")
print("ok  a real front-end carries no SIM_* at all")

# --- 4. a registry written before this feature loads with defaults ------------------------------
tmp.write_text(json.dumps([{"host_id": 7, "name": "Old", "alias": "old", "family": "dgx-spark",
                            "source": "v4l2"}]))
entries = pp.load_registry()
check(len(entries) == 1 and entries[0].sim_transport == "memory" and entries[0].sim_bytes == 0,
      "a pre-sim registry should load with sim defaults, not crash")
print("ok  a registry written before sim existed still loads")

print("\nall sim host-config checks passed" if not bad else "\nsim host-config checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("sim host-config checks failed")
