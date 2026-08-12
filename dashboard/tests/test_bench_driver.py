"""Drive Bench across two fake hosts and assert the multi-host run behaves.

No device is touched: `launch` and `host_state` are stubs, and the timing constants are collapsed
so a run that would take minutes on the bench finishes in under a second here.
"""
import json
import io
import pathlib
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import bench as B

_ORIGINAL_TIMING = (B.SETTLE_SECONDS, B.CAPTURE_TIMEOUT,
                    B.LAUNCH_TIMEOUT_COLD, B.LAUNCH_TIMEOUT_WARM)
B.SETTLE_SECONDS = 0.0
B.CAPTURE_TIMEOUT = 3.0
B.LAUNCH_TIMEOUT_COLD = 2.0
B.LAUNCH_TIMEOUT_WARM = 2.0

launches = []          # (host_id, action)
runs = {1: None, 2: None}
started = {1: None, 2: None}
seq = [0]
log_tokens = {1: None, 2: None}
launch_commands = {1: None, 2: None}


def launch(host_id, action, config):
    launches.append((host_id, action))
    seq[0] += 1
    runs[host_id] = f"run{seq[0]}"
    started[host_id] = time.time()
    if action != "stop":
        log_tokens[host_id] = f"{seq[0]:032x}"
        launch_commands[host_id] = f"RUN_LOG_TOKEN={log_tokens[host_id]} run_app start"


def host_state(host_id):
    return {"run_id": runs[host_id], "status": "live" if runs[host_id] else "down",
            "run_started_at": started[host_id], "clocks": {"locked": True},
            "source": "roce", "gpu": "fake", "graphics_enabled": False,
            "last_launch_log_token": log_tokens[host_id],
            "last_launch_command": launch_commands[host_id]}


collected_logs = []
def collect_log(host_id, token):
    assert all(actions[-1] == "stop" for actions in (
        [[action for hid, action in launches if hid == current] for current in (1, 2)]
    ) if actions), "no runtime log may be read before every touched host is stopped"
    collected_logs.append((host_id, token))
    return {"ok": True, "data": f"complete log for {token}\n".encode()}


tmp = tempfile.mkdtemp()
b = B.Bench(launch, host_state, tmp, collect_runtime_log=collect_log)
b.register(1, {"kernel": "roi"}, "T7000 · base", repeats=2, samples=4)
b.register(2, {"kernel": "roi"}, "Mini · base", repeats=1, samples=4)

ok, err = b.start([1, 2])
assert ok, err
assert b.run["total"] == 3, b.run["total"]

# Feed samples for whichever host is capturing, the way collector.py does.
deadline = time.time() + 25
while b.run["active"] and time.time() < deadline:
    for hid in (1, 2):
        cap = b.capture_for(hid, runs[hid])
        if cap:
            cap.feed(1, 0, 1.0, 0.5, None, None, time.time())
    time.sleep(0.02)

assert not b.run["active"], "run never finished"
assert b.run["phase"] == "done", b.run

# Both machines were primed cold once and then only warm-restarted.
per_host = {}
for hid, action in launches:
    per_host.setdefault(hid, []).append(action)
# start (the discarded cold priming), then a warm restart per point, then the closing stop.
assert per_host[1][0] == "start" and set(per_host[1][1:-1]) == {"restart"}, per_host[1]
assert per_host[2][0] == "start" and set(per_host[2][1:-1]) == {"restart"}, per_host[2]
assert per_host[1].count("start") == 1 and per_host[2].count("start") == 1, per_host
print("ok  one cold priming per host, everything else warm")

# EVERY machine the run touched is stopped when it finishes. It used to leave the last
# configuration running -- which is usually the AI antagonist at full tilt, so an unattended run
# left a device loading its GPU indefinitely after the numbers were already collected.
assert per_host[1][-1] == "stop" and per_host[2][-1] == "stop", per_host
assert "stopped" in b.run["message"], b.run["message"]
print("ok  every device is stopped when the run finishes")

# Three rows: two repeats on host 1, one on host 2.
assert len(b.results) == 3, [r["label"] for r in b.results]
assert sorted((r["host_id"], r["repeat"]) for r in b.results) == [(1, 1), (1, 2), (2, 1)]
print("ok  three result rows across two hosts")
assert len(collected_logs) == 3 and all(
    row["runtime_log"]["status"] == "complete" for row in b.results), collected_logs
assert all((pathlib.Path(tmp) / row["runtime_log"]["log_file"]).is_file()
           for row in b.results)
print("ok  complete per-run logs are pulled only after the entire queue stops")
bundle = b.result_bundle()
from labctl.api import DashboardClient
DashboardClient._verify_bundle(bundle)
with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
    bundled_names = archive.namelist()
assert len([name for name in bundled_names if name.endswith(".log")]) == 3
assert len([name for name in bundled_names if name.endswith(".command.txt")]) == 3
print("ok  result bundles checksum-bind every complete log and exact launch command")

# snapshot() hands each host only its own rows, which is what the per-host pane reads.
assert len(b.snapshot(1)["results"]) == 2 and len(b.snapshot(2)["results"]) == 1
print("ok  per-host snapshot partitions results")

# A second start while one is active must be refused, not queued behind it.
b.run["active"] = True
ok2, err2 = b.start([1])
assert not ok2 and "already running" in err2, (ok2, err2)
b.run["active"] = False
print("ok  concurrent start refused")

# Empty queues -> a clear error rather than an empty run.
b.clear_queue(1)
b.clear_queue(2)
ok3, err3 = b.start([1, 2])
assert not ok3 and "no experiments" in err3, (ok3, err3)
print("ok  empty queue refused")

# --- the one-time label migration -------------------------------------------------------------
# A queue written by the build that baked the device name into the label must come back clean, so
# the UI's unconditional prepend does not print the machine twice.
names = {1: "Bench T7000", 2: "Mini"}
old = tempfile.mkdtemp()
p = pathlib.Path(old)
p.mkdir(parents=True, exist_ok=True)
(p / "queue.json").write_text(json.dumps({
    "queue": {"1": [{"id": 1, "label": "Bench T7000 · nbody 32k", "repeats": 1, "samples": 100,
                     "config": {}}],
              "2": [{"id": 2, "label": "Mini · baseline", "repeats": 1, "samples": 100,
                     "config": {}}]},
    "next_id": 3}))       # no label_v -> pre-migration
(p / "results.json").write_text(json.dumps([
    {"host_id": 1, "experiment_id": 1, "label": "Bench T7000 · nbody 32k", "repeat": 1,
     "spans": {}, "config": {}},
    {"host_id": 2, "experiment_id": 2, "label": "already clean", "repeat": 1,
     "spans": {}, "config": {}},
]))

b2 = B.Bench(launch, host_state, old, host_name=lambda hid: names[hid])
assert b2.queue[1][0]["label"] == "nbody 32k", b2.queue[1][0]["label"]
assert b2.queue[2][0]["label"] == "baseline", b2.queue[2][0]["label"]
assert b2.results[0]["label"] == "nbody 32k", b2.results[0]["label"]
assert b2.results[1]["label"] == "already clean", b2.results[1]["label"]
print("ok  stored labels are stripped of the baked-in device name")

# It is a ONE-TIME migration: reloading must not strip a second time, and a label that legitimately
# starts with the device name after the migration has to survive.
assert json.loads((p / "queue.json").read_text())["label_v"] == B.LABEL_VERSION
b2.queue[1][0]["label"] = "Bench T7000 · deliberate"
b2._save()
b3 = B.Bench(launch, host_state, old, host_name=lambda hid: names[hid])
assert b3.queue[1][0]["label"] == "Bench T7000 · deliberate", b3.queue[1][0]["label"]
print("ok  the migration does not run twice")

# CSV carries the device name in its own column, since the label no longer does.
csv_text = b.csv()
assert csv_text.splitlines()[0].split(",")[:3] == ["at", "host_id", "host"], csv_text.splitlines()[0]
assert "outcome" in csv_text.splitlines()[0].split(","), csv_text.splitlines()[0]
assert "aborted" in csv_text.splitlines()[0].split(","), csv_text.splitlines()[0]
print("ok  csv export carries a host name column")

# --- editing a registered point -----------------------------------------------------------------
# Changing your mind about a label, a repeat count or a sample target is not changing the
# experiment: none of them affect WHAT is measured. The config deliberately is not editable -- it
# was captured from the controls at registration, and that is the only guarantee the queue makes.
b.register(1, {"kernel": "roi"}, "editable", repeats=1, samples=500)
eid = b.queue[1][-1]["id"]
ok, err = b.update(1, eid, label="renamed", repeats=5, samples=4000)
e = [x for x in b.queue[1] if x["id"] == eid][0]
assert ok and (e["label"], e["repeats"], e["samples"]) == ("renamed", 5, 4000), (ok, err, e)
print("ok  a registered point can be relabelled and re-dialled")

assert b.update(1, eid, repeats=999)[0] and \
    [x for x in b.queue[1] if x["id"] == eid][0]["repeats"] == 20, "repeats must be clamped"
assert not b.update(1, 999999, label="x")[0], "an unknown id must be refused, not silently ignored"
print("ok  edits are clamped, and an unknown point is refused")

# Refused while a run is active: the driver expanded the queue into points when it started, so an
# edit now would change the table without changing what is being measured.
b.run = {"active": True}
ok, err = b.update(1, eid, label="mid-run")
assert not ok and "running" in err, (ok, err)
assert [x for x in b.queue[1] if x["id"] == eid][0]["label"] == "renamed", "and must not apply"
b.run = None
print("ok  editing is refused while a run is active")

# ...and refused once it has been MEASURED, which is the rule that keeps the registered table and
# the results table from ever disagreeing about what one experiment is called.
b.register(1, {"kernel": "roi"}, "measured-already", repeats=1, samples=100)
mid = b.queue[1][-1]["id"]
b.results.append({"host_id": 1, "experiment_id": mid, "label": "measured-already", "repeat": 1})
ok, err = b.update(1, mid, label="rename me")
assert not ok and "already been measured" in err, (ok, err)
assert [x for x in b.queue[1] if x["id"] == mid][0]["label"] == "measured-already"
print("ok  a measured experiment cannot be relabelled or re-dialled")

# --- auto labels are a NUMBER plus a name resolved later ---------------------------------------
#
# The default label used to be generated from the config ("nbody 32k · DA3-BASE @504 · no knobs"),
# which made it a word-for-word duplicate of the Configuration column beside it and no use as a
# handle. It is now "<device>-<n>" -- but the DEVICE PART IS NOT STORED. A name baked in at
# registration goes stale the moment someone renames the machine, and after a rename there is no
# string left to match against; that is exactly what LABEL_VERSION = 2 had to migrate out of.
names = {1: "T7000", 2: "Mini"}
b4 = B.Bench(launch, host_state, str(pathlib.Path(tmp) / "auto"),
             host_name=lambda hid: names[hid])
e1 = b4.register(1, {"kernel": "roi"})
e2 = b4.register(1, {"kernel": "nbody", "bodies": 32768})
e3 = b4.register(2, {"kernel": "roi"})
assert e1["label"] == "" and e1["seq"] == 1, e1
assert e2["seq"] == 2, e2
assert e3["seq"] == 1, "numbering is PER DEVICE, so each machine starts at 1: %r" % (e3,)
assert b4.display_label(1, e1) == "T7000-1", b4.display_label(1, e1)
assert b4.display_label(1, e2) == "T7000-2"
assert b4.display_label(2, e3) == "Mini-1"
# No config text anywhere in a stored auto label -- that duplication is the thing being removed.
assert "nbody" not in e2["label"], e2

# A rename reaches every auto label, including already-measured rows, because nothing stored the
# old name. This is the property that baking "T7000-1" into the label would have destroyed.
names[1] = "Renamed Box"
assert b4.display_label(1, e1) == "Renamed Box-1", b4.display_label(1, e1)

# A typed label wins and is stored verbatim.
e4 = b4.register(1, {"kernel": "roi"}, "my baseline")
assert e4["label"] == "my baseline"
assert b4.display_label(1, e4) == "my baseline"

# Deleting the last point frees its number rather than leaving a permanent gap.
b4.unregister(1, e4["id"])
assert b4.register(1, {"kernel": "roi"})["seq"] == e4["seq"], "the freed number should be reused"
print("ok  auto labels number per device and resolve the name at display time")

# Clearing a label hands the point back to the default -- and a point registered before `seq`
# existed gets a number then, rather than every such row resolving to "<device>-1" and several
# rows sharing a name.
b4.queue[1].append({"id": 9001, "label": "old style · nbody 32k", "repeats": 1, "samples": 100,
                    "config": {}})           # no "seq": pre-dates the field
assert b4.update(1, 9001, label="")[0]
old_pt = [x for x in b4.queue[1] if x["id"] == 9001][0]
assert old_pt.get("seq"), "clearing a label on a legacy point must assign it a number"
assert len({b4.display_label(1, x) for x in b4.queue[1]}) == len(b4.queue[1]), \
    "auto labels must be unique per device: %r" % ([b4.display_label(1, x) for x in b4.queue[1]],)
print("ok  clearing a label restores the default without colliding")

# --- Start Selected is also the RE-MEASURE button -----------------------------------------------
#
# Nothing skips a point because it already has results: start() expands every repeat of every
# selected experiment, and _record appends. So ticking a measured point and pressing Start Selected
# captures it again and puts the new rows NEXT TO the old ones rather than replacing them, which is
# what you want when you are checking whether a number was real. The tooltips say so, because it is
# not guessable from the button.
b5 = B.Bench(launch, host_state, str(pathlib.Path(tmp) / "resel"),
             host_name=lambda hid: "T7000")
m1 = b5.register(1, {"kernel": "roi"}, "already-run", repeats=2, samples=4)
m2 = b5.register(1, {"kernel": "nbody"}, "untouched", repeats=1, samples=4)
b5.results.append({"host_id": 1, "experiment_id": m1["id"], "label": "already-run", "repeat": 1,
                   "spans": {}, "config": {}})
b5.results.append({"host_id": 1, "experiment_id": m1["id"], "label": "already-run", "repeat": 2,
                   "spans": {}, "config": {}})

ok, err = b5.start([1], [m1["id"]])
assert ok, err
assert b5.run["total"] == 2, \
    "a fully measured point must still expand to all its repeats: %r" % (b5.run["total"],)
b5.stop()
b5.run = None
print("ok  Start Selected re-runs a measured point rather than skipping it")

# ...and the selection genuinely restricts the run, rather than being ignored.
ok, err = b5.start([1], [m2["id"]])
assert ok and b5.run["total"] == 1, (ok, err, b5.run["total"])
b5.stop()
b5.run = None
# A selection naming only points that have since been unregistered is refused with a reason of its
# own, not the generic "no experiments registered" -- those are different mistakes.
ok, err = b5.start([1], [999999])
assert not ok and "selected" in err, (ok, err)
print("ok  a selection restricts the run, and a stale one is refused by name")

# The CSV has no render step, so it must NAME an auto-labelled row rather than export a blank.
b4.results.append({"host_id": 1, "experiment_id": e1["id"], "label": "", "seq": 1,
                   "repeat": 1, "repeats": 1, "config": {"kernel": "roi"}, "spans": {}})
csv_text = b4.csv()
assert "Renamed Box-1" in csv_text, "an auto label must be resolved into the CSV:\n" + csv_text
print("ok  the CSV resolves auto labels instead of exporting an empty cell")

# --- one dead device must not cost you the run, or leave the others running -------------------
#
# Both halves of this were observed on the bench: two points ran on the first device, the second
# device never came up for its priming start, and the driver returned -- abandoning every
# remaining point AND skipping the loop that stops the machines it had started. The first device
# was left running the last configuration, which is usually the AI antagonist at full tilt.
launches2 = []
runs2 = {1: None, 2: None}
started2 = {1: None, 2: None}
seq2 = [0]

def launch2(host_id, action, config):
    launches2.append((host_id, action))
    if host_id == 2 and action in ("start", "restart"):
        return                      # device 2 never comes up, whatever it is asked
    seq2[0] += 1
    runs2[host_id] = f"r{seq2[0]}"
    started2[host_id] = time.time()

def host_state2(host_id):
    return {"run_id": runs2[host_id], "status": "live" if runs2[host_id] else "down",
            "run_started_at": started2[host_id], "clocks": {"locked": True},
            "source": "sim", "gpu": "fake", "graphics_enabled": False}

b6 = B.Bench(launch2, host_state2, str(pathlib.Path(tmp) / "dead"),
             host_name=lambda hid: f"h{hid}")
b6.register(1, {"kernel": "roi"}, "good-1", repeats=1, samples=4)
b6.register(2, {"kernel": "roi"}, "dead-1", repeats=1, samples=4)
b6.register(2, {"kernel": "roi"}, "dead-2", repeats=1, samples=4)
b6.register(1, {"kernel": "roi"}, "good-2", repeats=1, samples=4)

ok, err = b6.start([1, 2])
assert ok, err
deadline = time.time() + 40
while b6.run["active"] and time.time() < deadline:
    for hid in (1, 2):
        cap = b6.capture_for(hid, runs2[hid])
        if cap:
            cap.feed(1, 0, 1.0, 0.5, None, None, time.time())
    time.sleep(0.02)
assert not b6.run["active"], "the run never finished: %r" % (b6.run,)

# Device 1's points BOTH ran, even though device 2 is interleaved between them.
got = {(r["host_id"], r["label"]): r for r in b6.results}
for lbl in ("good-1", "good-2"):
    r = got.get((1, lbl))
    assert r and not r.get("aborted"), f"{lbl} should have measured cleanly: {r}"
print("ok  a dead device does not abandon the other device's points")

# Device 2's points are RECORDED as failures with a reason, not silently missing -- a row you can
# see beats a gap you have to notice.
for lbl in ("dead-1", "dead-2"):
    r = got.get((2, lbl))
    assert r is not None, f"{lbl} must appear as a failed row, not vanish"
    assert r.get("aborted"), f"{lbl} must carry a reason: {r}"
assert "priming" in got[(2, "dead-1")]["aborted"], got[(2, "dead-1")]["aborted"]
assert "skipped" in got[(2, "dead-2")]["aborted"], got[(2, "dead-2")]["aborted"]
print("ok  a dead device's points are recorded as failures, with reasons")

# And EVERY machine the run started is stopped, including on this failure path.
assert ("stop" in [a for h, a in launches2 if h == 1]), \
    "device 1 must be stopped even though device 2 killed the run: %r" % (launches2,)
assert b6.run["phase"] == "done", \
    "the run finished -- one unplugged device does not make the others' results a failure: %r" % (b6.run,)
assert "skipped" in b6.run["message"], b6.run["message"]
print("ok  every started device is stopped, on the failure path too")

# The same guarantee when the USER stops a run mid-flight.
b7 = B.Bench(launch, host_state, str(pathlib.Path(tmp) / "userstop"), host_name=lambda hid: "h")
b7.register(1, {"kernel": "roi"}, "x", repeats=8, samples=100000)
launches.clear()
b7.start([1])
time.sleep(0.5)
b7.stop()
deadline = time.time() + 20
while b7.run["active"] and time.time() < deadline:
    time.sleep(0.05)
assert not b7.run["active"], "stop did not end the run"
assert ("stop" in [a for h, a in launches if h == 1]), \
    "a user stop must also stop the device: %r" % (launches,)
assert b7.run["phase"] == "stopped", b7.run
assert len(b7.results) == 1 and b7.results[0].get("outcome") == "aborted", b7.results
assert b7.results[0].get("aborted") == "stopped by user", b7.results[0]
print("ok  a user stop stops the device and classifies the interrupted capture as Aborted")

# A controller-side preflight rejection never launches a remote command. It must therefore not
# inherit the previous successful run's token/command when the failure row is persisted.
stale_token = log_tokens[1]
stale_command = launch_commands[1]
def reject_without_launch(host_id, action, config):
    if action == "restart":
        return {"ok": False, "error": "PREEMPT_RT unavailable"}
    return launch(host_id, action, config)

b7a = B.Bench(reject_without_launch, host_state,
              str(pathlib.Path(tmp) / "preflight-log-identity"))
b7a.register(1, {"kernel": "roi"}, "preflight rejection", repeats=1, samples=100)
ok, err = b7a.start([1])
assert ok, err
deadline = time.time() + 10
while b7a.run["active"] and time.time() < deadline:
    time.sleep(0.05)
assert not b7a.run["active"], b7a.run
failed_log = b7a.results[-1]["runtime_log"]
assert failed_log.get("token") is None and not failed_log.get("launch_command"), failed_log
assert log_tokens[1] == stale_token and launch_commands[1] == stale_command
print("ok  preflight rejection cannot inherit a preceding run's log identity")

# --- quiet capture: the stream is DOWN while the numbers are being taken ----------------------
#
# The point of option 3. The continuous tail costs the device ~0.10 ms on compute p50 and ~0.15 ms
# on p99 -- more than the 5 s host probe, which was the opposite of the prediction. A benchmark
# point is the run whose numbers get quoted, so it is the one run that must not be streamed while
# it is being taken.
import struct
REC = B.__dict__.get("metrics_wire", None)
import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "server"))
from labctl.metrics_wire import RECORD as WIRE

quiet_events = []            # ("begin"|"end", host_id), in order
def q_begin(hid): quiet_events.append(("begin", hid))
def q_end(hid):   quiet_events.append(("end", hid))

def fake_records(hid):
    # 140 records, 1 ms apart. More than the target on purpose: the capture must STOP at the
    # target rather than swallowing the whole file, which is what makes a 2000-sample point
    # mean 2000 samples. (register() clamps samples to a minimum of 100, so 100 is the
    # smallest target that survives -- asking for 20 silently becomes 100.)
    # v3 order: frame_idx, t0, t1, tf, t2, ai, aux, tm
    out = []
    base = 1_000_000_000_000
    for i in range(140):
        t1 = base + i * 1_000_000
        tf = t1 + 400_000          # prep 0.4 ms
        t2 = tf + 700_000          # compute 0.7 ms
        t0 = t1 - 200_000          # transport 0.2 ms
        out.append((i, t0, t1, tf, t2, 0, 0, 0, 75_000))
    # The read happens INSIDE the window, repeatedly, against a growing file. That is how the
    # driver knows when the target has been reached without a live sample count -- and it is why
    # an over-budget configuration is waited out rather than truncated at a fixed duration.
    # Each read is one `cat`; the point is that nothing is STREAMING, not that nothing is read.
    assert ("begin", hid) in quiet_events, "the window must be open before the file is read"
    assert quiet_events[-1] == ("begin", hid), \
        "the reads belong inside the window, not after it: %r" % (quiet_events,)
    return out

b8 = B.Bench(launch, host_state, str(pathlib.Path(tmp) / "quiet"), host_name=lambda hid: "h",
             quiet=(q_begin, q_end), read_records=fake_records)
b8.register(1, {"kernel": "roi"}, "quiet-1", repeats=1, samples=100)
ok, err = b8.start([1])
assert ok, err
deadline = time.time() + 60
while b8.run["active"] and time.time() < deadline:
    time.sleep(0.05)
assert not b8.run["active"], "quiet run never finished: %r" % (b8.run,)

assert quiet_events[0] == ("begin", 1) and ("end", 1) in quiet_events, quiet_events
begins = [e for e in quiet_events if e[0] == "begin"]
ends = [e for e in quiet_events if e[0] == "end"]
assert len(begins) == len(ends), "every suspend must be matched by a resume: %r" % (quiet_events,)
print("ok  the live stream is suspended for the capture and always resumed")

# The samples came from the FILE and the spans are right.
r = b8.results[-1]
assert r["spans"]["compute"]["n"] == 100, \
    "the capture must stop at the target, not swallow the file: %r" % (r["spans"]["compute"],)
assert abs(r["spans"]["compute"]["p50"] - 0.7) < 0.01, r["spans"]["compute"]
assert abs(r["spans"]["prep"]["p50"] - 0.4) < 0.01, r["spans"]["prep"]
assert abs(r["spans"]["transport"]["p50"] - 0.2) < 0.01, r["spans"]["transport"]
assert r["seconds"] == 0.1, "quiet capture duration must come from the record window: %r" % r
assert not r.get("aborted"), r
print("ok  spans and duration are computed from the run file, matching the live path")

# An unreadable file is an aborted point with a reason, not a hang or a silent zero.
b9 = B.Bench(launch, host_state, str(pathlib.Path(tmp) / "quiet2"), host_name=lambda hid: "h",
             quiet=(lambda h: None, lambda h: None), read_records=lambda hid: [])
b9.register(1, {"kernel": "roi"}, "unreadable", repeats=1, samples=100)
b9.start([1])
deadline = time.time() + 60
while b9.run["active"] and time.time() < deadline:
    time.sleep(0.05)
assert b9.results[-1].get("aborted"), b9.results[-1]
assert "could not be read" in b9.results[-1]["aborted"], b9.results[-1]["aborted"]
print("ok  an unreadable run file is a reported failure, not a silent empty result")

# A user stop during the one quiet SSH read is not a readback failure. The cancellation produces
# no measurement bytes, but its result row must retain the user's intent as a distinct outcome.
import threading
quiet_stop_seen = threading.Event()
b10 = None
def cancelled_records(hid, samples=None, fps=None, timeout=None):
    quiet_stop_seen.set()
    while not b10._stop.is_set():
        time.sleep(0.01)
    return {"critical": [], "ai": [], "errors": ["capture cancelled"]}

b10 = B.Bench(launch, host_state, str(pathlib.Path(tmp) / "quiet-stop"),
              host_name=lambda hid: "h", quiet=(lambda h: None, lambda h: None),
              read_records=cancelled_records)
b10.register(1, {"kernel": "roi"}, "cancelled", repeats=2, samples=100)
ok, err = b10.start([1])
assert ok, err
assert quiet_stop_seen.wait(10), "quiet capture never started"
assert b10.run["message"] == "measurement in progress — live monitoring paused", b10.run
b10.stop()
deadline = time.time() + 20
while b10.run["active"] and time.time() < deadline:
    time.sleep(0.05)
assert not b10.run["active"] and b10.run["phase"] == "stopped", b10.run
assert len(b10.results) == 1, b10.results
assert b10.results[0].get("outcome") == "aborted", b10.results[0]
assert b10.results[0].get("aborted") == "stopped by user", b10.results[0]
print("ok  a user-cancelled quiet capture is Aborted, not a readback failure")

B.SETTLE_SECONDS, B.CAPTURE_TIMEOUT, B.LAUNCH_TIMEOUT_COLD, B.LAUNCH_TIMEOUT_WARM = _ORIGINAL_TIMING
print("\nall bench driver checks passed")
