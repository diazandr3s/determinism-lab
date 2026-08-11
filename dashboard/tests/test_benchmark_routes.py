"""Check /benchmark routing for the whole-lab actions the Experiments page sends.

The page has no host_id to send -- it drives every device -- so run_all / stop / clear_queue_all /
clear_results_all must be answered before the per-host lookup that would otherwise 400 them.
"""
import pathlib
import sys
import contextlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import server


class FakeBench:
    def __init__(self):
        self.calls = []

    def start(self, host_ids, exp_ids=None):
        self.calls.append(("start", list(host_ids), exp_ids))
        return True, ""

    def stop(self):
        self.calls.append(("stop",))

    def clear_results(self, host_id=None):
        self.calls.append(("clear_results", host_id))

    def clear_queue_all(self):
        self.calls.append(("clear_queue_all",))

    def register(self, *a):
        self.calls.append(("register",) + a)
        return {"id": 1}

    def update(self, *a, **kw):
        self.calls.append(("update",) + a + (kw,))
        return True, ""

    def validate_physical_source(self, host_id, exp_ids, readiness, source=None):
        self.calls.append(("validate_source", host_id, list(exp_ids), readiness, source))
        return {
            "schema": "determinism-lab/physical-source-evidence/v1",
            "source": "hsb", "device_uuid": "11111111-1111-4111-8111-111111111111",
            "metric_caveat": "cross-clock remains experimental",
        }


class FakeSelf:
    def _json(self, obj, code=200):
        return code, obj


server.BENCH = FakeBench()
server.HOSTS = {1: ("a", "r"), 2: ("b", "r")}
for host_id in server.HOSTS:
    server.state[host_id]["graphics"] = False
    server.state[host_id]["graphics_observed_at"] = server.time.time()
    server.state[host_id]["graphics_observation_source"] = "host_probe"


class FakeProfile:
    def __init__(self, host_id):
        self.device_uuid = "11111111-1111-4111-8111-111111111111"
        self.target_fingerprint_sha256 = "9" * 64
        self.readiness = {"status": "ready", "host_id": host_id}
        self.source = "roce"


fake_profiles = {host_id: FakeProfile(host_id) for host_id in server.HOSTS}
server._device_operation_lease = lambda host_ids: contextlib.nullcontext({
    host_id: fake_profiles[host_id] for host_id in host_ids
})
server.platform_profile.profiles = lambda: fake_profiles
server.platform_profile.record_physical_source_validation = lambda hid, device_uuid, evidence: {
    "source": evidence["source"], "qualification_scope": "physical_and_synthetic",
}
invalidated = []
server.platform_profile.invalidate_physical_result_evidence = (
    lambda host_ids, reason: invalidated.append((list(host_ids), reason)) or list(host_ids)
)
fs = FakeSelf()
call = lambda hid, body: server.Handler._benchmark(fs, hid, body)

# Whole-lab actions intentionally have no host_id; `_benchmark` therefore ignores this argument.
code, out = call(0, {"action": "run_all"})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("start", [1, 2], None), server.BENCH.calls[-1]
print("ok  run_all drives every registered host, in id order")

# Start Selected rides the SAME route with exp_ids attached, because the driver, the refusals and
# the progress state are identical and only the expansion differs. `None` vs a list is the whole
# distinction. A malformed selection is rejected rather than silently widening to "run everything".
code, out = call(0, {"action": "run_all", "exp_ids": [3, 7]})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("start", [1, 2], [3, 7]), server.BENCH.calls[-1]
code, out = call(0, {"action": "run_all", "exp_ids": "3,7"})
assert code == 400 and not out["ok"], (code, out)
assert server.BENCH.calls[-1] == ("start", [1, 2], [3, 7]), server.BENCH.calls[-1]
print("ok  run_all carries a selection when given one, and rejects a malformed one")

code, out = call(0, {"action": "stop"})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("stop",)
print("ok  stop does not need a host")

code, out = call(0, {"action": "clear_queue_all"})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("clear_queue_all",)
print("ok  clear_queue_all atomically clears the whole registered table")

code, out = call(0, {"action": "clear_results_all"})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("clear_results", None)
assert invalidated[-1][0] == [1, 2]
print("ok  clear_results_all clears every host")

# Per-host actions still refuse an unknown host.
code, out = call(99, {"action": "register", "config": {}})
assert code == 400 and out["error"] == "unknown host", (code, out)
print("ok  per-host actions still validate the host")

# Registration and editing expose one strict public range. They never reinterpret a typo, bool,
# zero sentinel, or out-of-range request by clamping it inside Bench.
for body, wanted in (
    ({"action": "register", "config": {}, "repeats": 100, "samples": 2000}, "repeats"),
    ({"action": "register", "config": {}, "repeats": 1, "samples": 0}, "samples"),
    ({"action": "register", "config": {}, "repeats": True, "samples": 2000}, "repeats"),
    ({"action": "update_exp", "id": 1, "samples": 50001}, "samples"),
    ({"action": "register", "config": []}, "run request must be an object"),
    ({"action": "register", "config": ""}, "run request must be an object"),
    ({"action": "register", "config": 0}, "run request must be an object"),
    ({"action": "register", "config": False}, "run request must be an object"),
    ({"action": "register", "config": None}, "run request must be an object"),
):
    before = list(server.BENCH.calls)
    code, out = call(1, body)
    assert code == 400 and wanted in out["error"], (body, code, out)
    assert server.BENCH.calls == before, (body, server.BENCH.calls)
code, out = call(1, {"action": "register", "config": {}, "repeats": 20, "samples": 50000})
assert code == 200 and server.BENCH.calls[-1][-3:] == (20, 50000, True), \
    server.BENCH.calls[-1]
print("ok  register/update reject count coercion and clamping at the public API")

# A browser disables this button, but the API boundary must independently reject a crafted custom
# artifact request. The current queue driver can launch only reviewed lifecycle adapters.
original_validate = server.control.validate_run_request
original_canonicalize = server.control.canonicalize_run_request
original_resolve = server.control.resolve_application
try:
    server.control.validate_run_request = lambda config, profile: ""
    server.control.canonicalize_run_request = lambda config: dict(config)

    class ObserveOnly:
        launchable = False

    server.control.resolve_application = lambda config: ObserveOnly()
    before = list(server.BENCH.calls)
    code, out = call(1, {
        "action": "register", "config": {"application_id": "custom-observer"},
    })
    assert code == 400 and "observe-only" in out["error"], (code, out)
    assert server.BENCH.calls == before, server.BENCH.calls
finally:
    server.control.validate_run_request = original_validate
    server.control.canonicalize_run_request = original_canonicalize
    server.control.resolve_application = original_resolve
print("ok  observe-only applications cannot be registered through a crafted API request")

before = list(server.BENCH.calls)
code, out = call(1, {
    "action": "register", "config": {}, "graphics_expected": True,
})
assert code == 200 and server.BENCH.calls[-1][-1] is True, out
code, out = call(1, {
    "action": "register", "config": {"graphical_desktop": False},
    "graphics_expected": True,
})
assert code == 400 and "must match" in out["error"], out
server.state[1]["graphics_observed_at"] = server.time.time() - 60
code, out = call(1, {"action": "register", "config": {"graphical_desktop": False}})
assert code == 200 and server.BENCH.calls[-1][-1] is False, out
server.state[1]["graphics_observed_at"] = server.time.time()
print("ok  registration captures staged Graphical Desktop state independently of current GDM")

# Labels are untrusted exported data. Reject non-text, controls, invalid Unicode and unbounded
# values before either registry mutation path sees them.
for body, wanted in (
    ({"action": "register", "config": {}, "label": 7}, "label must be a string"),
    ({"action": "register", "config": {}, "label": "line\nbreak"}, "control characters"),
    ({"action": "register", "config": {}, "label": "x" * 121}, "at most 120"),
    ({"action": "register", "config": {}, "label": "\ud800"}, "valid UTF-8"),
    ({"action": "update_exp", "id": 1, "label": ["not", "text"]},
     "label must be a string"),
):
    before = list(server.BENCH.calls)
    code, out = call(1, body)
    assert code == 400 and wanted in out["error"], (body, code, out)
    assert server.BENCH.calls == before, (body, server.BENCH.calls)
print("ok  register/update reject unsafe or unbounded labels before mutation")

# The legacy single-host run now passes a list.
code, out = call(2, {"action": "run"})
assert code == 200 and server.BENCH.calls[-1] == ("start", [2], None), server.BENCH.calls[-1]
print("ok  legacy per-host run still works")

code, out = call(2, {"action": "run", "exp_ids": [21, 22]})
assert code == 200 and server.BENCH.calls[-1] == ("start", [2], [21, 22]), server.BENCH.calls[-1]
code, out = call(2, {"action": "run", "exp_ids": "21,22"})
assert code == 400 and server.BENCH.calls[-1] == ("start", [2], [21, 22]), (code, out)
print("ok  per-host run carries selected experiment ids and rejects malformed selections")

# Physical-source validation is an explicit preview/apply operation over exactly two experiment
# IDs. The server owns the result evidence and immutable device lease; the browser cannot submit
# an evidence object of its own.
code, out = call(1, {"action": "validate_source", "exp_ids": [41, 42], "apply": False})
assert code == 200 and out["ok"] and not out["applied"], (code, out)
assert server.BENCH.calls[-1][:3] == ("validate_source", 1, [41, 42])
assert server.BENCH.calls[-1][-1] is None
code, out = call(1, {"action": "validate_source", "source": "hsb",
                     "exp_ids": [41, 42], "apply": False})
assert code == 200 and server.BENCH.calls[-1][-1] == "hsb", (code, out)
code, out = call(1, {"action": "validate_source", "exp_ids": [41, 42], "apply": True})
assert code == 200 and out["applied"], (code, out)
for malformed in ({"exp_ids": "41,42", "apply": False},
                  {"exp_ids": [41, 42], "apply": "yes"}):
    code, out = call(1, {"action": "validate_source", **malformed})
    assert code == 400 and not out["ok"], (malformed, code, out)
print("ok  physical-source validation previews before its explicit apply")

code, out = call(1, {"action": "nonsense"})
assert code == 400, (code, out)
print("ok  unknown action rejected")

print("\nall routing checks passed")
