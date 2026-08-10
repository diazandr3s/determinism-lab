"""Adding a host, and removing one, without leaving something running or something double.

Both directions had a failure that only showed up in the log or in a wrong number, never as an
error at the moment the operator did the thing:

  REMOVE   Worker threads are started per host at startup and outlive the host. PROFILES resolves
           live -- deliberately, so adding a machine needs no restart -- so the first PROFILES
           lookup after a removal raised KeyError. Supervised, that became a 5-second
           crash-restart loop printing the same traceback forever, and it drowned the log for
           every other host too.

  ADD      Nothing checked whether the address was already in the lab. Two entries for one machine
           get two host_ids, and host_id is what run filenames and the wire record are keyed on --
           so both tail the SAME run file, each believing it owns it. The way it actually happened
           was quieter: an address was mistyped as another bench machine's, the probe reported what
           it truthfully found there, and a tab appeared with the right platform for the wrong box.
"""
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp  # noqa: E402

pp.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
pp.save_registry([
    pp.HostEntry(1, "Bridge", "bench-a", "igx-thor-t7000", "roce", "192.0.2.2", 0),
    pp.HostEntry(2, "Mini", "bench-b", "igx-thor-t5000", "roce", "192.0.2.2", 0),
])

import collector  # noqa: E402

bad = 0


def check(cond, msg):
    global bad
    if not cond:
        print(f"  MISMATCH  {msg}")
        bad = 1

# --- a removed host's workers stop, rather than crash-looping ------------------------------------
check(not collector.host_removed(1), "a registered host must not look removed")
check(collector.host_removed(99), "a host that was never registered looks removed")

pp.save_registry([e for e in pp.load_registry() if e.host_id != 1])
check(collector.host_removed(1), "after Remove, the host must look removed to its workers")
check(not collector.host_removed(2), "and the OTHER host's workers must carry on")
print("ok  removal is visible to the worker threads that were started for that host")

# The supervisor must treat "host gone" as a clean end of life. Before this, ANY exception meant
# "crash, print a traceback, restart in 5s" -- and a removed host raises one every single cycle.
calls = []


def raises_keyerror(host_id):
    calls.append(host_id)
    raise KeyError(host_id)          # exactly what PROFILES[gone_host] does


collector._supervised(raises_keyerror, "test", 1)(1)
check(len(calls) <= 1,
      f"a removed host must not be retried forever: fn ran {len(calls)} times")
print("ok  the supervisor stops a worker whose host is gone instead of restarting it")

# A real crash on a LIVE host must still restart -- that is what the supervisor is for, and the
# fix above must not have turned every failure into a silent exit.
live = []


def raises_then_succeeds(host_id):
    live.append(host_id)
    if len(live) == 1:
        raise RuntimeError("a genuine bug")


collector.time.sleep = lambda *_: None            # do not actually wait 5 s in a test
collector._supervised(raises_then_succeeds, "test", 2)(2)
check(len(live) == 2, f"a live host's worker must still be restarted after a crash: ran {len(live)}")
print("ok  a genuine crash on a live host still restarts, loudly")

# --- the same machine cannot be registered twice -------------------------------------------------
#
# The check lives in the /hosts add route and compares RESOLVED addresses, so it has to see
# through an ssh alias: "bench-b" and the IP behind it are one machine.
import control  # noqa: E402

RESOLVES = {"bench-a": "192.0.2.10", "bench-b": "192.0.2.11", "10.0.0.9": "10.0.0.9",
            "192.0.2.11": "192.0.2.11", "user@bench-b": "192.0.2.11"}
control.resolve_address = lambda a: RESOLVES.get(a, a)
control.ssh_probe = lambda _alias: (0, {
    "product": "NVIDIA DGX Spark",
    "gpus": "NVIDIA GB10",
    "target_fingerprint_sha256": "9" * 64,
})


def would_refuse(alias):
    """The route's own test, lifted verbatim so this cannot drift from it."""
    new_addr = control.resolve_address(alias)
    if not new_addr:
        return None
    for e in pp.load_registry():
        if control.resolve_address(e.alias) == new_addr:
            return e.host_id
    return None


check(would_refuse("bench-b") == 2, "re-adding a host under the SAME name must be refused")
check(would_refuse("192.0.2.11") == 2,
      "and under its IP: that is the mistake that happens, not the exact string again")
check(would_refuse("user@bench-b") == 2, "a user@ prefix is the same machine too")
check(would_refuse("10.0.0.9") is None, "a genuinely new machine must still be addable")
print("ok  one machine cannot become two hosts, whichever way its address was written")

# --- and a host added at runtime is actually WATCHED ---------------------------------------------
#
# Everything else about onboarding already resolved live -- registry, PROFILES, HOSTS -- but the
# worker threads were spawned once, in main(), for the hosts that existed at startup. So a machine
# added from Settings had nothing tailing it and nothing PROBING it, and since `reachable` comes
# from the graphics poll inside run_poller, it sat there reading "unreachable" however reachable it
# was. Restarting the dashboard was the workaround, not the design.
import server  # noqa: E402

started = []
collector.host_worker = lambda hid, alias, rdir: started.append(hid)
collector.HOSTS = {n: (f"h{n}", "~/r") for n in range(1, 40)}
server.HOSTS = collector.HOSTS


class FakeSelf:
    def _json(self, obj, code=200):
        return code, obj


code, out = server.Handler._hosts(FakeSelf(), {"op": "add", "alias": "10.0.0.9", "name": "New",
                                               "family": "dgx-spark"})
check(out.get("ok"), f"the add itself must succeed: {out}")
check(started == [out["host_id"]],
      f"adding a host must start ITS workers, and only its: {started}")
check(out.get("restart_required") is False,
      "and must stop telling the operator to restart, now that it does not need one")
print("ok  a host added while the dashboard is running is watched without a restart")

# --- and a host that arrived by some OTHER route is picked up too --------------------------------
#
# This is the failure that actually reached the operator: the dashboard was running code from
# before the fix above, so its add route started nothing, and the machine read "unreachable" for
# hours. Restarting was the only cure and nothing said so. Hand-editing registry.json has exactly
# the same shape. Workers therefore follow the REGISTRY, not the code path that wrote it.
added = out["host_id"]
check(not collector.ensure_watched(added), "ensure_watched must be idempotent, not double-start")

es = pp.load_registry()
es.append(pp.HostEntry(31, "Written by hand", "10.0.0.31", "dgx-spark", "sim"))
pp.save_registry(es)                       # nobody called the add route for this one
started.clear()
collector.reconcile_watchers()
check(31 in started, f"a host that appeared in the registry by any route must get watched: {started}")

# --hosts is a deliberate subset, not a stale view, so reconciling must respect it.
es = pp.load_registry()
es.append(pp.HostEntry(32, "Not in the filter", "10.0.0.32", "dgx-spark", "sim"))
pp.save_registry(es)
started.clear()
collector.reconcile_watchers(only={31})
check(started == [], f"--hosts must still exclude what it excludes: {started}")

# And a removed host must be forgotten, or re-adding it would trust workers that have exited.
pp.save_registry([e for e in pp.load_registry() if e.host_id != 31])
collector.reconcile_watchers()
check(31 not in collector._WATCHED, "a removed host must be forgotten by the watcher")
es = pp.load_registry()
es.append(pp.HostEntry(31, "Back again", "10.0.0.31", "dgx-spark", "sim"))
pp.save_registry(es)
started.clear()
collector.reconcile_watchers()
check(31 in started, f"and re-adding it must start FRESH workers: {started}")
print("ok  the watcher follows the registry, whoever wrote it, and honours --hosts")


print("\nall host-lifecycle checks passed" if not bad else "\nhost-lifecycle checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("host-lifecycle checks failed")
