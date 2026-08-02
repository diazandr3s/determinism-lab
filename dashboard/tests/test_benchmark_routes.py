"""Check /benchmark routing for the whole-lab actions the Experiments page sends.

The page has no host_id to send -- it drives every device -- so run_all / stop / clear_results_all
must be answered before the per-host lookup that would otherwise 400 them.
"""
import pathlib
import sys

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


class FakeSelf:
    def _json(self, obj, code=200):
        return code, obj


server.BENCH = FakeBench()
server.HOSTS = {1: ("a", "r"), 2: ("b", "r")}
fs = FakeSelf()
call = lambda hid, body: server.Handler._benchmark(fs, hid, body)

# The page posts no host_id at all; do_POST defaults it to 1, but even a bogus one must work.
code, out = call(0, {"action": "run_all"})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("start", [1, 2], None), server.BENCH.calls[-1]
print("ok  run_all drives every registered host, in id order")

# Start Selected rides the SAME route with exp_ids attached, because the driver, the refusals and
# the progress state are identical and only the expansion differs. `None` vs a list is the whole
# distinction, so a malformed exp_ids must degrade to "run everything" rather than to an empty run.
code, out = call(0, {"action": "run_all", "exp_ids": [3, 7]})
assert code == 200 and out["ok"], out
assert server.BENCH.calls[-1] == ("start", [1, 2], [3, 7]), server.BENCH.calls[-1]
code, out = call(0, {"action": "run_all", "exp_ids": "3,7"})
assert server.BENCH.calls[-1] == ("start", [1, 2], None), \
    "a non-list exp_ids must fall back to running everything: %r" % (server.BENCH.calls[-1],)
print("ok  run_all carries a selection when given one, and ignores a malformed one")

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

# The legacy single-host run now passes a list.
code, out = call(2, {"action": "run"})
assert code == 200 and server.BENCH.calls[-1] == ("start", [2], None), server.BENCH.calls[-1]
print("ok  legacy per-host run still works")

code, out = call(1, {"action": "nonsense"})
assert code == 400, (code, out)
print("ok  unknown action rejected")

print("\nall routing checks passed")
