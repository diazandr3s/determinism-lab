"""Check /benchmark routing for the whole-lab actions the Experiments page sends.

The page has no host_id to send -- it drives every device -- so run_all / stop / clear_results_all
must be answered before the per-host lookup that would otherwise 400 them.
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

    def register(self, *a):
        self.calls.append(("register",) + a)
        return {"id": 1}

    def update(self, *a, **kw):
        self.calls.append(("update",) + a + (kw,))
        return True, ""


class FakeSelf:
    def _json(self, obj, code=200):
        return code, obj


server.BENCH = FakeBench()
server.HOSTS = {1: ("a", "r"), 2: ("b", "r")}
server._device_operation_lease = lambda host_ids: contextlib.nullcontext({
    host_id: object() for host_id in host_ids
})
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

code, out = call(0, {"action": "clear_results_all"})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("clear_results", None)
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
assert code == 200 and server.BENCH.calls[-1][-2:] == (20, 50000), server.BENCH.calls[-1]
print("ok  register/update reject count coercion and clamping at the public API")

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

code, out = call(1, {"action": "nonsense"})
assert code == 400, (code, out)
print("ok  unknown action rejected")

print("\nall routing checks passed")
