"""Determinism Lab benchmarking — registered experiments, fixed-N capture, driver loop.

The live dashboard answers "what is this machine doing right now". This module answers the other
question: "what does this configuration measure, reproducibly, so I can put it in a table next to
another one". Those are different jobs and they want different sampling.

Three pieces:

  Capture   accumulates a FIXED number of samples from one run, after a settle window, for every
            span the run produces. Pure accumulator, fed from the aggregator's reader thread.
  Registry  the list of experiments the user has registered (a full config + repeats + label),
            and the results collected so far. Persisted, so a matrix survives an aggregator
            restart and results are never only in a browser tab.
  Driver    the loop: launch a point, wait for it to actually be live, capture, next.

Why capture separately instead of reading the live window: the live deques are a sliding window
sized for charting, they start after a 3 s display warmup rather than a measurement settle, and
they keep moving while you read them. A benchmark sample set has to be a closed set of n samples
taken from a known window of one known run, or "n=2000, p99=x" does not mean anything.
"""

import csv
import io
import json
import threading
import time
from pathlib import Path

# ---------------------------------------------------------------------------------------------
# Sampling policy. These are the two numbers that decide whether a result is defensible, so they
# are named, explained and in one place rather than sprinkled through the driver.

# Percentile estimates need roughly n >= 10/(1-p) samples before the quoted quantile stops being
# dominated by which particular frames happened to be slow: 1000 for p99, 10000 for p99.9. 2000 is
# 2x the p99 requirement -- p99 is then the 20th worst sample, not the 2nd -- and at 60 fps it
# costs ~33 s per point, which keeps a 16-point matrix inside 15 minutes. It is deliberately NOT
# enough for p99.9, and nothing here reports p99.9.
DEFAULT_SAMPLES = 2000

# Discard window at the start of every run. MEASURED rather than guessed: settle_profile.py
# buckets a 10-minute run by elapsed time and prints the opening buckets in MADs from steady
# state. The transient is confined to the first ~2 s -- first-frame CUDA/TensorRT init, Holoviz
# warmup, GPU clock ramp -- and everything after that is stationary. 10 s is 5x that, which buys
# margin for the near-budget and over-budget configurations, where the pipeline takes longer to
# reach whatever queue depth it settles at and where the transient was not separately measured.
#
# An earlier proposal here was 30 s, from intuition. It was wrong by more than 10x, and the only
# reason we know is that it got measured. If you change this, measure it again.
SETTLE_SECONDS = 10.0

# A capture that cannot reach its target is finished anyway rather than hanging the whole matrix.
# Over budget the pipeline drops frames, so 2000 samples can take far longer than 33 s; this is
# the point past which we stop waiting and report what we have, flagged `short`.
CAPTURE_TIMEOUT = 240.0

# How long to wait for a launched point to actually start producing data. A cold start on a
# sensor-bridge host does an FPGA reset and PTP re-convergence, which is the slow case.
LAUNCH_TIMEOUT_WARM = 150.0
LAUNCH_TIMEOUT_COLD = 300.0

# The camera runs at 60 fps, so a frame's whole host-side path (arrival -> result ready) has this
# long before the next frame arrives. Used only to report a miss percentage; it is not enforced.
FRAME_BUDGET_MS = 1000.0 / 60.0

SPANS = ("compute", "prep", "transport", "ai")

# Bumped when the MEANING of a stored label changes, so a persisted queue can be migrated rather
# than silently reinterpreted. v2: the device name is no longer part of the label -- the UI adds it
# from the registry when it draws the table, which is what makes a rename relabel old rows.
LABEL_VERSION = 2


def summarize(vals):
    """Percentile summary of a sample set. The single percentile implementation in this server."""
    if not vals:
        return {}
    s = sorted(vals)
    n = len(s)
    mean = sum(s) / n
    var = sum((x - mean) ** 2 for x in s) / n
    # Nearest-rank on a 0-based sorted list. No interpolation: these are observed latencies, and
    # an interpolated p99 is a number no frame ever took.
    q = lambda p: s[min(n - 1, int(p * (n - 1) + 0.5))]
    return {
        "n": n, "min": round(s[0], 3), "mean": round(mean, 3), "p50": round(q(0.50), 3),
        "p90": round(q(0.90), 3), "p99": round(q(0.99), 3), "max": round(s[-1], 3),
        "std": round(var ** 0.5, 3),
    }


class Capture:
    """A closed set of n samples from one run, taken after that run has settled.

    Owned by the driver, fed by the aggregator's reader thread. The two never touch it at the same
    time by construction: the reader stops feeding the moment `done` is set, and the driver only
    reads the sample lists after seeing `done`.
    """

    def __init__(self, run_id, samples, budget_ms=FRAME_BUDGET_MS):
        self.run_id = run_id
        self.target = samples
        self.budget_ms = budget_ms
        self.data = {k: [] for k in SPANS}
        self.gaps = 0            # frames the pipeline never delivered during the capture window
        self.misses = 0          # frames whose host-side path exceeded the frame budget
        self.host_frames = 0     # frames for which the host-side path was measurable
        self.started_at = None   # wall time of the first accepted sample
        self.done = False
        self.aborted = None      # reason string, or None

    def feed(self, frame_idx, last_frame, compute, prep, transport, ai, now):
        if self.done:
            return
        if self.started_at is None:
            self.started_at = now
        # A jump in the sensor's frame index is a frame the pipeline never processed. Counted
        # inside the capture window only, so it describes THIS configuration rather than including
        # the drops every pipeline takes while starting up.
        if last_frame is not None and frame_idx > last_frame + 1:
            self.gaps += int(frame_idx - last_frame - 1)
        d = self.data
        d["compute"].append(compute)
        if prep is not None:
            d["prep"].append(prep)
            # The deadline that matters is the whole host-side path: from the frame arriving to
            # the result being ready. Reported as a percentage rather than pass/fail because "how
            # often" is the interesting question in a determinism lab.
            self.host_frames += 1
            if prep + compute > self.budget_ms:
                self.misses += 1
        if transport is not None:
            d["transport"].append(transport)
        if ai is not None:
            d["ai"].append(ai)
        if len(d["compute"]) >= self.target:
            self.done = True

    def finish(self, reason=None):
        self.done = True
        if reason:
            self.aborted = reason

    def result(self):
        return {
            "spans": {k: summarize(v) for k, v in self.data.items()},
            "gaps": self.gaps,
            "budget_ms": round(self.budget_ms, 2),
            "deadline_miss_pct": (round(100.0 * self.misses / self.host_frames, 2)
                                  if self.host_frames else None),
            "seconds": round((time.time() - self.started_at), 1) if self.started_at else 0.0,
            "samples_target": self.target,
            "short": len(self.data["compute"]) < self.target,
            "aborted": self.aborted,
        }


class Bench:
    """Experiment registry + benchmark driver, one instance for the whole aggregator.

    `launch(host_id, action, config)` and `host_state(host_id)` are injected so this module never
    imports the aggregator -- the aggregator owns ssh and the live state, this owns the schedule.
    `host_state` must return a dict with at least run_id, status and clocks.

    `host_name(host_id)` is injected for the same reason and used only for the export. The UI puts
    the device's name in front of every label at render time so a rename is picked up everywhere;
    a CSV has no render time, so the name is resolved into a column as the file is written.
    """

    def __init__(self, launch, host_state, store_dir, host_name=None,
                 quiet=None, read_records=None):
        self._launch = launch
        self._host_state = host_state
        # (begin, end) for suspending this host's live stream, and a reader for the finished run
        # file. None on both -> the driver behaves as it did before, streaming throughout, which
        # is what the unit tests use unless they are specifically exercising quiet capture.
        self._quiet = quiet
        self._read_records = read_records
        self._host_name = host_name or (lambda hid: f"host {hid}")
        self.dir = Path(store_dir)
        self._lock = threading.Lock()
        self._captures = {}        # host_id -> Capture, armed. Read lock-free by the reader.
        self.queue = {}            # host_id -> [experiment]
        self.results = []          # every completed point, newest last
        self._next_id = 1
        self.run = None            # live driver state, or None
        self._stop = threading.Event()
        self._load()

    # -- persistence ---------------------------------------------------------------------------
    # Results live on disk from the moment they exist. A measurement that only exists in a browser
    # tab is one refresh away from having to be re-run, and re-running is minutes of bench time.

    def _load(self):
        label_v = 1
        try:
            q = json.loads((self.dir / "queue.json").read_text())
            self.queue = {int(k): v for k, v in q.get("queue", {}).items()}
            self._next_id = int(q.get("next_id", 1))
            label_v = int(q.get("label_v", 1))
        except (OSError, ValueError):
            pass
        try:
            self.results = json.loads((self.dir / "results.json").read_text())
        except (OSError, ValueError):
            self.results = []
        if label_v < LABEL_VERSION:
            self._strip_baked_host_names()
            self._save()

    def _strip_baked_host_names(self):
        """One-time: drop the device name that used to be baked into stored labels.

        The UI now prepends the device's name when it draws the table, so a name in the stored
        label would print twice. Stripping is done HERE, once, rather than guessed at render time,
        because after a rename the old name is simply gone -- there is no string left to match
        against, and a table reading "Bench T7000 · T7000 · baseline" is the best a heuristic can
        do. Migrating the data has no such ambiguity: right now the stored prefix still equals the
        registry name, so this is the last moment the two can be matched with certainty.
        """
        n = 0
        for host_id, exps in self.queue.items():
            for exp in exps:
                n += self._strip_one(host_id, exp)
        for row in self.results:
            n += self._strip_one(row.get("host_id"), row)
        if n:
            print(f"[bench] removed the device name from {n} stored label(s); the UI adds it now",
                  flush=True)

    def _strip_one(self, host_id, obj):
        prefix = f"{self._host_name(host_id)} · "
        if isinstance(obj.get("label"), str) and obj["label"].startswith(prefix):
            obj["label"] = obj["label"][len(prefix):] or obj["label"]
            return 1
        return 0

    def _save(self):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / "queue.json").write_text(json.dumps(
                {"queue": {str(k): v for k, v in self.queue.items()},
                 "next_id": self._next_id, "label_v": LABEL_VERSION}, indent=1))
            (self.dir / "results.json").write_text(json.dumps(self.results, indent=1))
        except OSError as exc:
            print(f"[bench] could not persist to {self.dir}: {exc}", flush=True)

    # -- registry ------------------------------------------------------------------------------

    def _next_seq(self, host_id):
        """The next auto-label number for this device.

        Derived from the highest seq currently in that host's queue rather than kept in a counter,
        so it survives a restart without another persisted field, and so deleting the last point
        frees its number instead of leaving a gap. Numbers are per DEVICE -- "T7000-1" and
        "Mini-1" are both first points, which is what someone reading the table expects.
        """
        used = [e.get("seq") or 0 for e in self.queue.get(host_id, [])]
        return max(used, default=0) + 1

    def display_label(self, host_id, exp):
        """What this point is CALLED, resolved now rather than stored.

        One place, because three consumers need the same answer and they must not drift: the live
        progress line (`run.point`, which the UI matches rows against), the CSV export (which has
        no render step, so the name has to become a column value), and the UI itself.
        """
        lbl = (exp or {}).get("label") or ""
        if lbl:
            return lbl
        return f"{self._host_name(host_id)}-{(exp or {}).get('seq') or 1}"

    def register(self, host_id, config, label="", repeats=1, samples=DEFAULT_SAMPLES):
        exp = {
            "id": self._next_id,
            # AUTO-LABELLED POINTS STORE NO NAME, ONLY A NUMBER.
            #
            # The default label is "<device>-<n>", but the device part is NOT baked in here. It is
            # resolved wherever the label is displayed, from the registry, for the same reason
            # expLabel() has always done it: a name stored on the day you registered goes stale the
            # moment someone renames the machine in Settings, and after a rename there is no string
            # left to match against -- which is exactly the mess LABEL_VERSION = 2 had to migrate
            # out of once already. A sequence number cannot go stale.
            #
            # It also stops being a duplicate of the Configuration column. The label used to be
            # generated FROM the config ("nbody 32k · DA3-BASE @504 · no knobs"), so the table
            # printed the same sentence twice and neither column was a short handle you could
            # refer to out loud.
            "label": label or "",
            "seq": self._next_seq(host_id),
            "repeats": max(1, min(20, int(repeats or 1))),
            "samples": max(100, min(50000, int(samples or DEFAULT_SAMPLES))),
            "config": config,
            # WHEN it was registered. The queue survives an aggregator restart, so a point can sit
            # in it for days -- and "did I register this before or after I changed the cabling"
            # is not answerable from a label. Stamped here rather than derived from the id,
            # because ids are monotonic but say nothing about wall-clock time.
            "registered_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self._next_id += 1
            self.queue.setdefault(host_id, []).append(exp)
            self._save()
        return exp

    def update(self, host_id, exp_id, label=None, repeats=None, samples=None):
        """Change one's mind about a registered point, without re-registering it.

        Only the three things that do not affect WHAT is measured: its name, how many times, and
        how many samples. The CONFIG is deliberately not editable -- it was captured from the
        controls at registration, and letting it be edited here would break the one guarantee the
        queue makes, that a row describes the configuration the dashboard actually staged.

        Refuses while a run is active: the driver expanded the queue into points when it started,
        so an edit now would show in the table without changing what is being measured.

        Refuses once the point HAS RESULTS, which is the more important rule. A measured row is a
        record -- it carries a timestamp, a clock-lock state and a configuration, and it has very
        likely been exported. Renaming the queue entry afterwards leaves the two tables disagreeing
        about what the same experiment is called, and changing its sample count leaves repeats of
        "one experiment" that are not comparable with each other. If you want different settings,
        register another point; that is what the queue is for.
        """
        with self._lock:
            if self.run and self.run.get("active"):
                return False, "a benchmark is running"
            if any(r.get("experiment_id") == exp_id and r.get("host_id") == host_id
                   for r in self.results):
                return False, "this experiment has already been measured"
            for e in self.queue.get(host_id, []):
                if e["id"] != exp_id:
                    continue
                if label is not None:
                    e["label"] = str(label)[:120]
                    # Clearing the box hands the point back to the auto default, so it needs a
                    # number. Points registered before `seq` existed have none, and every one of
                    # them would otherwise resolve to "<device>-1" -- several rows sharing a name
                    # is worse than the config-derived label they came from. Assigned lazily, and
                    # only when there is genuinely no number to keep.
                    if not e["label"] and not e.get("seq"):
                        e["seq"] = self._next_seq(host_id)
                if repeats is not None:
                    e["repeats"] = max(1, min(20, int(repeats)))
                if samples is not None:
                    e["samples"] = max(100, min(200000, int(samples))) if int(samples) else \
                        DEFAULT_SAMPLES
                self._save()
                return True, ""
            return False, f"no experiment {exp_id} on host {host_id}"

    def unregister(self, host_id, exp_id):
        with self._lock:
            self.queue[host_id] = [e for e in self.queue.get(host_id, []) if e["id"] != exp_id]
            self._save()

    def clear_queue(self, host_id):
        with self._lock:
            self.queue[host_id] = []
            self._save()

    def clear_results(self, host_id=None):
        with self._lock:
            self.results = [r for r in self.results
                            if host_id is not None and r["host_id"] != host_id]
            self._save()

    # -- capture hookup ------------------------------------------------------------------------

    def capture_for(self, host_id, run_id):
        """The armed capture for this host, if it belongs to this run. Called per record."""
        cap = self._captures.get(host_id)
        if cap is None or cap.done:
            return None
        if cap.run_id != run_id:
            # The run changed underneath the capture -- someone restarted the app, or the driver's
            # own launch landed late. Blending two runs is exactly what the run_id guard exists to
            # prevent, so this set is thrown away rather than half-filled.
            cap.finish("run changed mid-capture")
            return None
        return cap

    # -- driver --------------------------------------------------------------------------------

    def start(self, host_ids, exp_ids=None):
        """Run the queues of `host_ids`, in the order given, as ONE run.

        `exp_ids` restricts it to a chosen subset (the Start Selected button); None means the whole
        queue of every host listed.

        One run rather than one per host, even when several machines are selected. They do not
        contend for anything physical, so parallel would be faster -- but a measurement you are not
        watching is a measurement nobody trusts, and two progress bars advancing at once is how a
        failed launch on machine B goes unnoticed while you read machine A. Sequential also keeps
        the operator's own laptop out of the picture: one ssh tail under load at a time.
        """
        wanted = None if exp_ids is None else {int(x) for x in exp_ids}
        with self._lock:
            if self.run and self.run.get("active"):
                return False, "a benchmark is already running"
            points = []
            for host_id in host_ids:
                for exp in self.queue.get(host_id, []):
                    if wanted is not None and exp["id"] not in wanted:
                        continue
                    for r in range(exp["repeats"]):
                        points.append((host_id, exp, r + 1))
            if not points:
                return False, ("none of the selected experiments are still registered"
                               if wanted is not None else "no experiments registered")
            self.run = {"active": True, "host_id": points[0][0], "total": len(points), "index": 0,
                        "point": None, "repeat": 0, "phase": "starting", "captured": 0,
                        "target": 0, "started_at": time.time(), "message": "", "batch": []}
        self._stop.clear()
        threading.Thread(target=self._drive, args=(points,), daemon=True).start()
        return True, ""

    def stop(self):
        self._stop.set()
        cap = self._captures.get((self.run or {}).get("host_id"))
        if cap:
            cap.finish("stopped by user")

    def _set(self, **kw):
        with self._lock:
            if self.run:
                self.run.update(kw)

    def _drive(self, points):
        # Which machines this run actually started. Owned here rather than inside _drive_inner so
        # the `finally` below can stop them WHATEVER happened -- see the note on that block.
        primed = set()
        try:
            self._drive_inner(points, primed)
        except Exception as exc:  # a crashed driver must not look like a finished one
            import traceback
            traceback.print_exc()
            self._set(active=False, phase="failed", message=f"driver error: {exc}")
        finally:
            for host_id in {p[0] for p in points}:
                self._captures.pop(host_id, None)
            # STOP EVERY MACHINE THIS RUN STARTED, on every exit path.
            #
            # This used to sit at the end of _drive_inner, after the point loop -- so it ran only
            # when the run finished normally. Every early return skipped it: a failed priming, a
            # user pressing Stop, an exception. The observed consequence was a device left running
            # after the driver had given up on a LATER host, which is the AI antagonist loading a
            # GPU indefinitely with nobody watching. That is the exact failure the loop was written
            # to prevent, defeated by where it was written.
            for host_id in sorted(primed):
                try:
                    self._launch(host_id, "stop", {})
                except Exception:  # noqa: BLE001 - a failed stop must not lose the results
                    import traceback
                    traceback.print_exc()
            with self._lock:
                if self.run:
                    self.run["active"] = False
                self._save()

    def _drive_inner(self, points, primed):
        dead = set()   # hosts whose priming failed; their remaining points are skipped
        for i, (host_id, exp, repeat) in enumerate(points):
            if self._stop.is_set():
                self._set(active=False, phase="stopped", message="stopped by user")
                return
            # RESOLVED, not the stored label: the UI matches its live row against this
            # string, and an auto-labelled point stores "".
            self._set(host_id=host_id, index=i, point=self.display_label(host_id, exp),
                      repeat=repeat,
                      phase="launching", captured=0, target=exp["samples"], message="")

            # Every measured point is a WARM restart, including the first. A cold start does an
            # FPGA reset and PTP re-convergence on the sensor-bridge hosts; a warm one does not.
            # Mixing the two inside a matrix would make point 1 incomparable to the rest for no
            # benefit, so the first time we touch a machine we bring it up once, throw that run
            # away, and measure only warm restarts from then on. Once per HOST, not once per run:
            # a queue spanning three machines needs three primings, and using the first machine's
            # would leave the other two with a cold row at the top of their block.
            # A machine whose priming failed is skipped for the REST of the run, with a failure
            # row per point so the table says why rather than silently missing them.
            if host_id in dead:
                self._record_failure(host_id, exp, repeat,
                                     "skipped: this device never came up for its priming start")
                continue

            if host_id not in primed:
                primed.add(host_id)
                if not self._running(host_id):
                    self._set(phase="priming",
                              message="cold start (discarded) so every point is warm")
                    self._launch(host_id, "start", exp["config"])
                    if not self._wait_live(host_id, None, LAUNCH_TIMEOUT_COLD):
                        # SKIP THIS HOST, do not abandon the run.
                        #
                        # It used to `return`, which threw away every remaining point on every
                        # OTHER machine too -- so one unplugged webcam on the third device cost
                        # you the whole matrix, including hosts that were working perfectly. The
                        # warm-restart failure a few lines below has always recorded and carried
                        # on; priming simply never got the same treatment.
                        dead.add(host_id)
                        self._record_failure(
                            host_id, exp, repeat,
                            "the app never came up for the priming start")
                        continue
                    self._set(phase="launching", message="")
            prev_run = (self._host_state(host_id) or {}).get("run_id")
            self._launch(host_id, "restart", exp["config"])
            if not self._wait_live(host_id, prev_run, LAUNCH_TIMEOUT_WARM):
                self._record_failure(host_id, exp, repeat, "the app never went live")
                continue

            st = self._host_state(host_id) or {}
            run_id = st.get("run_id")
            self._set(phase="settling")
            # The settle window is timed from the run's first record, which the aggregator already
            # tracks -- not from here, which would start the clock before the app has a pipeline.
            deadline = time.time() + SETTLE_SECONDS + 30
            while time.time() < deadline and not self._stop.is_set():
                started = (self._host_state(host_id) or {}).get("run_started_at")
                if started and (time.time() - started) >= SETTLE_SECONDS:
                    break
                time.sleep(0.25)
            if self._stop.is_set():
                self._set(active=False, phase="stopped", message="stopped by user")
                return

            # ---- QUIET CAPTURE -------------------------------------------------------------
            #
            # The live stream comes DOWN for the length of this window, and the samples are read
            # out of the run file afterwards.
            #
            # Measured, and the reason is not the one I expected: the continuous `tail -f` costs
            # the device ~0.10 ms on compute p50 and ~0.15 ms on p99 -- more than the 5 s host
            # probe, which barely touches those two. A benchmark point is precisely the run whose
            # numbers get quoted, so it is the one run that should not be streamed while it is
            # being taken. See docs/findings/dashboard_footprint_on_measured_hosts.md.
            #
            # The app is already writing every record to disk. Nothing is lost but this host's
            # live chart, for the length of one point.
            self._set(phase="capturing")
            cap = Capture(run_id, exp["samples"])

            if not self._read_records:
                # LIVE CAPTURE, the original path. Kept for a Bench constructed without the quiet
                # hooks -- the unit tests, and anything embedding this module without an ssh way
                # to read a run file back.
                self._captures[host_id] = cap
                t_end = time.time() + CAPTURE_TIMEOUT
                while not cap.done and time.time() < t_end and not self._stop.is_set():
                    self._set(captured=len(cap.data["compute"]))
                    time.sleep(0.2)
                if not cap.done:
                    cap.finish("timed out before reaching the sample target")
                # The poll exits on `done`, set by the sample that COMPLETES the set -- without
                # this the bar freezes one short and reads 1999/2000 forever.
                self._set(captured=len(cap.data["compute"]))
                self._captures.pop(host_id, None)
                self._record(host_id, exp, repeat, run_id, cap)
                if self._stop.is_set():
                    self._set(active=False, phase="stopped", message="stopped by user")
                    return
                continue

            # CLOCK STATE IS SNAPSHOTTED HERE, before the probe stands down.
            #
            # It is read at record time on the live path, but during a quiet window the probe is
            # not running, so that read returned {} -- silently dropping the clock-lock state, and
            # with it the UNLOCKED flag that says a row is not comparable with a locked one. A
            # dropped warning is worse than a missing number. The lock is a host setting rather
            # than a per-frame fact, so a value taken seconds earlier is the same value.
            clocks_at_start = dict((self._host_state(host_id) or {}).get("clocks") or {})
            self._quiet_begin(host_id)
            recs = []
            try:
                # WAIT FOR THE TARGET, not for a fixed duration.
                #
                # A first version waited `samples/60 x 2 + 15 s` and read once. That quietly
                # truncated every configuration delivering below ~24 fps -- which is precisely the
                # over-budget regime the lab exists to study, so the rows most worth having were
                # the ones being cut short. The streamed path waits up to CAPTURE_TIMEOUT for its
                # target; this now does the same.
                #
                # The file is re-read as it grows rather than streamed. Each read is one `cat` of
                # ~128 KB for a 2000-sample point; a handful of those across a capture is far less
                # work for the device than forwarding every record as it is written, which is the
                # whole reason for this path.
                need_s = exp["samples"] / 60.0
                first_read_at = time.time() + need_s + 2.0
                t_end = time.time() + CAPTURE_TIMEOUT
                while time.time() < t_end and not self._stop.is_set():
                    time.sleep(1.0)
                    if time.time() < first_read_at:
                        self._set(captured=len(cap.data["compute"]),
                                  message="measuring with the live stream down")
                        continue
                    recs = self._read_run(host_id)
                    cap = Capture(run_id, exp["samples"])
                    if recs:
                        self._fill_from_records(cap, recs, exp["samples"], finish_short=False)
                    self._set(captured=len(cap.data["compute"]),
                              message="measuring with the live stream down")
                    if cap.done:
                        break
                    # Re-read no more than every 10 s. Sooner would be a poll of its own.
                    first_read_at = time.time() + 10.0
                # ALWAYS READ AT LEAST ONCE before giving up. If CAPTURE_TIMEOUT is shorter than
                # one capture's worth of frames the loop above can expire before its first read,
                # and reporting "the run file could not be read back" would blame the file for a
                # timeout that was simply too short. Whatever the run managed is a short capture,
                # which is a result; nothing read at all is not.
                if not recs:
                    recs = self._read_run(host_id)
                    cap = Capture(run_id, exp["samples"])
                    if recs:
                        self._fill_from_records(cap, recs, exp["samples"], finish_short=False)
                    self._set(captured=len(cap.data["compute"]))
            finally:
                self._quiet_end(host_id)
            self._set(message="")

            self._set(phase="reading")
            if not recs:
                self._record_failure(host_id, exp, repeat,
                                     "the run file could not be read back")
                continue
            if not cap.done:
                cap.finish("timed out before reaching the sample target")
            self._set(captured=len(cap.data["compute"]))
            self._record(host_id, exp, repeat, run_id, cap, clocks=clocks_at_start)
            if self._stop.is_set():
                self._set(active=False, phase="stopped", message="stopped by user")
                return

        # Stopping the devices is _drive's `finally`, not here: it has to happen on the paths that
        # never reach this line either.
        #
        # "done" even when a host was skipped -- the run DID finish, and the failures are rows in
        # the table with reasons on them. Calling the whole run failed because one device was
        # unplugged would misdescribe the other devices' results, which are perfectly good.
        note = (f"; {len(dead)} device(s) skipped — see the failed rows" if dead else "")
        self._set(active=False, phase="done", index=len(points),
                  message=f"finished; {len(primed)} device(s) stopped{note}")

    # -- quiet capture -------------------------------------------------------------------------
    #
    # Injected like `launch` and `host_state` so this module still touches no device and no ssh
    # directly, and the driver test can drive all of it with plain functions.

    def _quiet_begin(self, host_id):
        if self._quiet:
            self._quiet[0](host_id)

    def _quiet_end(self, host_id):
        if self._quiet:
            self._quiet[1](host_id)

    def _read_run(self, host_id):
        return self._read_records(host_id) if self._read_records else []

    @staticmethod
    def _fill_from_records(cap, recs, target, finish_short=True):
        """Turn raw wire records into the same Capture the live path would have produced.

        THE SAME WINDOW AS THE LIVE PATH: discard SETTLE_SECONDS from the first stamped record,
        then take up to `target` samples. Anchored on t1, which is host-stamped on every front-end
        and therefore present even where t0 is not (the webcam has no hardware timestamp).

        Field order is v3: frame_idx, t0, t1, tf, t2, ai, aux, tm. Spans are computed here exactly
        as the reader computes them, and a record missing a stamp contributes to no span rather
        than to a wrong one.
        """
        NS = 1e6
        stamped = [r for r in recs if r[2] > 0]
        if not stamped:
            return
        t0 = min(r[2] for r in stamped)
        cutoff = t0 + SETTLE_SECONDS * 1e9
        last_frame = None
        now = time.time()
        for r in stamped:
            if r[2] < cutoff:
                continue
            if cap.done:
                break
            frame_idx, s_t0, s_t1, s_tf, s_t2, s_ai, _aux, _tm = r
            compute = (s_t2 - s_tf) / NS if (s_tf > 0 and s_t2 >= s_tf) else None
            if compute is None:
                continue
            prep = (s_tf - s_t1) / NS if (s_t1 > 0 and s_tf >= s_t1) else None
            transport = (s_t1 - s_t0) / NS if (s_t0 > 0 and s_t1 >= s_t0) else None
            ai = (s_ai / NS) if s_ai > 0 else None
            cap.feed(frame_idx, last_frame, compute, prep, transport, ai, now)
            last_frame = frame_idx
        # Only when the caller has stopped waiting. While a capture is still open this is
        # called repeatedly against a growing file, and finishing here would freeze the first
        # partial read as the result.
        if finish_short and not cap.done:
            cap.finish("the run ended before reaching the sample target")

    def _running(self, host_id):
        return (self._host_state(host_id) or {}).get("status") == "live"

    def _wait_live(self, host_id, prev_run, timeout):
        """Wait for a NEW run to be live. Keyed on run_id, not on status.

        Status alone is not enough: for the first seconds after a restart the previous run's file
        is still being tailed, so the host reports "live" while the data belongs to the run we are
        replacing. Requiring a different run_id is what makes the capture belong to this point.
        """
        end = time.time() + timeout
        while time.time() < end and not self._stop.is_set():
            st = self._host_state(host_id) or {}
            if st.get("status") == "live" and st.get("run_id") != prev_run:
                return True
            time.sleep(0.5)
        return False

    def _record(self, host_id, exp, repeat, run_id, cap, clocks=None):
        st = self._host_state(host_id) or {}
        row = {
            "host_id": host_id, "experiment_id": exp["id"], "label": exp["label"],
            # Carried so an auto-labelled row can be named at RENDER time, and so it
            # follows a later rename exactly as the queue entry does.
            "seq": exp.get("seq"),
            "repeat": repeat, "repeats": exp["repeats"], "run_id": run_id,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "config": exp["config"],
            # Provenance that decides whether the row can be compared with another one at all. An
            # unlocked GPU makes a result incomparable, and that fact has to travel WITH the row --
            # by the time anyone reads the table, the machine's state has moved on.
            # `clocks` is passed in on the quiet path, where the probe that fills it is
            # deliberately suspended for the capture window.
            "clocks": (clocks if clocks is not None else (st.get("clocks") or {})),
            "source": st.get("source"), "gpu": st.get("gpu"),
            "graphics_enabled": st.get("graphics_enabled"),
        }
        row.update(cap.result())
        with self._lock:
            self.results.append(row)
            if self.run:
                self.run.setdefault("batch", []).append(row)
            self._save()

    def _record_failure(self, host_id, exp, repeat, why):
        with self._lock:
            row = {"host_id": host_id, "experiment_id": exp["id"], "label": exp["label"],
            # Carried so an auto-labelled row can be named at RENDER time, and so it
            # follows a later rename exactly as the queue entry does.
            "seq": exp.get("seq"),
                   "repeat": repeat, "repeats": exp["repeats"], "run_id": None,
                   "at": time.strftime("%Y-%m-%d %H:%M:%S"), "config": exp["config"],
                   "spans": {}, "gaps": 0, "deadline_miss_pct": None, "seconds": 0.0,
                   "samples_target": exp["samples"], "short": True, "aborted": why,
                   "clocks": {}, "source": None, "gpu": None, "graphics_enabled": None}
            self.results.append(row)
            if self.run:
                self.run.setdefault("batch", []).append(row)
            self._save()

    # -- views ---------------------------------------------------------------------------------

    def snapshot(self, host_id):
        with self._lock:
            run = dict(self.run) if self.run and self.run.get("host_id") == host_id else None
            if run:
                run.pop("batch", None)
            return {
                "queue": list(self.queue.get(host_id, [])),
                "run": run,
                "results": [r for r in self.results if r["host_id"] == host_id],
                "settle_s": SETTLE_SECONDS,
                "default_samples": DEFAULT_SAMPLES,
            }

    def csv(self, host_id=None):
        rows = [r for r in self.results if host_id is None or r["host_id"] == host_id]
        cols = ["at", "host_id", "host", "label", "repeat", "run_id", "samples_target", "short",
                "gaps", "deadline_miss_pct", "budget_ms", "seconds", "clocks_locked",
                "clocks_sm_mhz", "source", "gpu", "graphics_enabled"]
        cfg_keys = sorted({k for r in rows for k in (r.get("config") or {})})
        stat_keys = ("n", "min", "mean", "p50", "p90", "p99", "max", "std")
        cols += [f"cfg_{k}" for k in cfg_keys]
        cols += [f"{s}_{k}" for s in SPANS for k in stat_keys]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            flat = {c: r.get(c) for c in cols}
            flat["host"] = self._host_name(r["host_id"])
            # A CSV has no render step, so an auto-labelled row has to be NAMED here or it exports
            # as an empty cell. Resolved through the same helper the UI and the progress line use,
            # so a spreadsheet and the dashboard cannot disagree about what a point is called.
            flat["label"] = self.display_label(r["host_id"], r)
            flat["clocks_locked"] = (r.get("clocks") or {}).get("locked")
            flat["clocks_sm_mhz"] = (r.get("clocks") or {}).get("sm_mhz")
            for k in cfg_keys:
                flat[f"cfg_{k}"] = (r.get("config") or {}).get(k)
            for s in SPANS:
                st = (r.get("spans") or {}).get(s) or {}
                for k in stat_keys:
                    flat[f"{s}_{k}"] = st.get(k)
            w.writerow(flat)
        return buf.getvalue()


def describe(cfg):
    """A short human label for a configuration, used when the user does not supply one.

    Names only what is on, because a label listing every default reads as noise and the config
    travels with the row anyway.
    """
    bits = []
    k = cfg.get("kernel", "roi")
    bits.append(f"nbody {cfg.get('bodies', 0) // 1024}k" if k == "nbody" else f"kernel {k}")
    if cfg.get("load"):
        bits.append(f"{cfg.get('ai_model', 'AI')} @{cfg.get('ai_size', '?')}")
    else:
        bits.append("no AI")
    # Spelled out, not K1/K2/K3. These labels end up in the results table, in exported CSVs and in
    # whatever gets pasted into a report, where "K1+K2" means nothing to anyone who has not read
    # our spec -- and the names are the same ones on the buttons that set them, so a row can be
    # traced back to the control that produced it without a decoder ring.
    knobs = [n for n, on in (("RT Scheduler", cfg.get("rtos")),
                             ("Pinned Cores", cfg.get("pin")),
                             ("Green Context", cfg.get("greenctx"))) if on]
    if cfg.get("greenctx") and cfg.get("critical_sms"):
        knobs[-1] = f"Green Context {cfg['critical_sms']} SM"
    bits.append(" + ".join(knobs) if knobs else "no knobs")
    if cfg.get("distributed"):
        bits.append("distributed")
    if cfg.get("cam") or cfg.get("depth"):
        bits.append("viewers")
    return " · ".join(bits)
