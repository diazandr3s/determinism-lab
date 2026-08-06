# What the dashboard costs the machine it is measuring

The lab's premise is that a measured host runs the app and as close to nothing else as possible.
The dashboard reaches into every host over SSH, so it is part of "everything else" and has to be
measured rather than assumed negligible.

Measured on an IGX Thor T7000, 2026-08-03.

## The A/B: what each mechanism costs

Six cold-start runs, `--source sim --sim-transport memory` at 1920×1080 @60, 3000 samples each
after a 10 s settle, two per condition:

| condition | what is attached |
|---|---|
| **A** quiet | nothing — dashboard stopped |
| **C** tail only | the long-lived `tail -f` per host, host probe disabled |
| **B** full | the same `tail -f` **plus** the 5 s host probe (ssh + `nvidia-smi` + small reads) |

Means of two runs, in ms:

| condition | photon→mem p50 | prep p50 | compute p50 | compute p99 | compute max |
|---|---|---|---|---|---|
| A quiet | 0.082 | 0.473 | 0.400 | 1.270 | 1.591 |
| C tail only | 0.084 | 0.650 | **0.502** | **1.421** | 1.710 |
| B full | 0.089 | 0.624 | **0.523** | **1.415** | 2.337 |

| attribution | compute p50 | compute p99 | compute max |
|---|---|---|---|
| `tail -f` alone (C − A) | **+0.102** | **+0.151** | +0.119 |
| host probe alone (B − C) | +0.021 | −0.006 | +0.628 |

### The result is the opposite of the obvious guess

I expected the 5-second probe to dominate: it is a burst, and bursts make tails. **It does not.**
Against `tail -f`, the probe adds nothing measurable to p50 or p99 — +0.021 and −0.006 ms, both
inside the run-to-run spread.

**The continuous `tail -f` is the whole p50/p99 effect.** It is not idle: it is an SSH channel
encrypting and forwarding every metrics record as the app writes it, ~3.8 KB/s at 60 fps, plus the
sshd process that does it. Small, constant, and on the same cores as the critical thread.

The probe does appear in **max** (+0.63 ms), which is consistent with a 0.2 s burst twice in a 50 s
window: it lands on a handful of frames out of 3000, so it moves the worst sample and nothing else.
But `max` is a single observation and this is n=2 — treat that number as a hint, not a measurement.

**Working figures:** `tail -f` costs about **+0.10 ms on compute p50** and **+0.15 ms on p99**. The
5 s probe costs approximately nothing on those two, and may cost a few tenths of a ms on `max`.

## Does this affect registered experiments, or only live runs?

**Both, equally — and the dominant term cannot simply be switched off for benchmarks.**

The benchmark driver does not have a quieter path. It is fed by *the same* `tail -f`: records
arrive over that SSH stream and are handed to `Capture`, which is what a registered experiment's
2000 samples are made of. `_record` also reads the clock-lock state, which comes from the host
probe. So a driven run carries the full footprint, and it is the run whose numbers get published.

That leaves three honest options, in increasing order of work:

1. **Accept it, and say so.** ~0.10 ms on compute p50 is a constant offset that both sides of an
   A/B carry, so comparisons are unaffected. Only absolute claims are.
2. **Pause the host probe during a capture.** Cheap to build — but the measurement above says it
   buys almost nothing on p50/p99. Do it for `max` if `max` matters to you, not for the rest.
3. **Stop streaming during a benchmark point.** ← **IMPLEMENTED**, see below.

## Quiet capture, as built

For the length of a benchmark point's capture window that host's live stream comes down entirely:
the `tail -f` is killed, the 5 s host probe stands down, and so does `latest_run` — which is the
same class of 5 s ssh burst and was easy to overlook because it is not the GPU query. The samples
are collected by one fixed-N remote reader: it keeps a single SSH shell open, polls file size and
target time at 1 Hz until the requested window is complete, then transfers that window. The spans
are computed with the same arithmetic the live reader uses. This removes the continuous live tail
and periodic probes, but it does not eliminate SSH during capture; the remaining reader's own
perturbation has not been isolated or quantified separately.

Verified on the bench by counting real `tail` processes on the device through a driven point:

```
phase=priming     real tail -f on device: 0
phase=launching   real tail -f on device: 1
phase=settling    real tail -f on device: 0
phase=capturing   real tail -f on device: 0     <- the measured window
phase=reading     real tail -f on device: 0
```

(The first attempt at that check used `pgrep -f "tail -f -c"`, which matched its own shell and
reported 1 everywhere. Count with `ps -eo args` and an exact match on the command, not `pgrep -f`.)

Two things that had to be got right:

- **The clock-lock state is snapshotted before the window opens.** It is filled by the probe, which
  is suspended, so reading it at record time returned `{}` — silently dropping the UNLOCKED flag
  that says a row is not comparable. A dropped warning is worse than a missing number.
- **Historical implementation (superseded): the window was timed, not counted.** That version
  waited `samples/60 × 2 + 15 s`, which could truncate slow/over-budget runs and was not an exact
  fixed-N boundary. The current reader snapshots aligned critical/AI file sizes after settle,
  waits for the next N critical records and N+1 AI records, and transfers that post-snapshot
  window once. Its bounded timeout scales as a fixed allowance plus two nominal N/FPS windows.

### The A/B through the driver — it did not reproduce the benefit

Run 2026-08-04 with the host verified idle (no coding session, load from kernel threads only,
NoMachine constant across both). Same registered point, order QUIET, STREAMED, STREAMED, QUIET:

| statistic | QUIET | STREAMED | delta |
|---|---|---|---|
| compute p50 | 0.500, 0.531 | 0.451, 0.481 | **+0.050 (quiet is worse)** |
| compute p99 | 1.403, 1.526 | 1.355, 1.390 | **+0.092 (quiet is worse)** |
| compute max | 1.677, 2.006 | 1.792, 1.958 | −0.034 (overlaps) |

**Quiet capture measured slightly HIGHER, not lower.** There is no mechanism by which removing an
SSH stream from the device makes its critical path slower, so the honest reading is not "quiet
capture is harmful" — it is that **something else dominates and n=2 is far too few to see through
it.** A 0.05 ms difference is well inside the drift this machine shows between runs.

### This casts doubt on the isolation that motivated the change

Condition A yesterday (0.383, 0.418) is **below everything measured today** (0.451–0.531),
*including* today's streamed runs. A was the only condition with no dashboard attached — but it was
also measured at a different time, on a host that had a coding session running at some point that
day. The isolation's headline claim, that `tail -f` costs ~0.10 ms on compute p50, rests on
comparing A against B and C, and if A's runs sat in a quieter moment than B's and C's for reasons
unrelated to the dashboard, the attribution is an artefact of when each condition happened to run.

**What is actually established:**

- `journalctl` vs `tail` on a file: 0.18 s wall / 0.06 s CPU vs unmeasurable. Directly timed on the
  device, not inferred from latency. That one stands.
- The quiet-capture mechanism works: the stream is verifiably down during the capture window.
- **Nothing about how much the stream costs.** That number needs the A/B/C isolation re-run now,
  on a host confirmed idle, with more than two runs per condition and the conditions interleaved.

Until then, quiet capture is a mechanism with an unproven benefit. It is cheap and it is tested,
but it should not be described as "removes ~0.1 ms from published numbers", because that figure is
no longer supported.

### What is NOT yet established

A driven point measured this way reports compute p50 ≈ 0.538 ms — close to the *streamed*
conditions (0.502–0.523) rather than the quiet baseline (0.400). That is unexplained, and it is not
a claim of success.

The most likely explanation is a confound rather than a failure: **conditions A/B/C were all cold
starts** (launched with a frame limit, run to completion), while a driven point is a **warm
restart** — which is the entire reason the driver primes each host and throws the first run away.
Cold and warm are different populations by design, so the two sets may simply not be comparable.

The clean test is an A/B *through the driver*: the same registered point measured with quiet
capture on and off. Until that is run, what is established is the **mechanism** (the stream is
verifiably down during the window) and not the **benefit**.

## Everything that touches the device, and what it costs

| Process | Cost on the device | When | Avoidable? |
|---|---|---|---|
| The app itself | the measurement | always | no — it is the subject |
| `tail -f` on the metrics file | **the dominant term: +0.10 ms compute p50, +0.15 ms p99** | continuously while the dashboard runs | only by not streaming — see option 3 |
| 5 s host probe (ssh + `nvidia-smi`) | 0.03 s wall, 0.02 s CPU | every 5 s, always | yes, but it buys little — see the attribution table |
| `tail -n 200` on the app log | below `/usr/bin/time`'s resolution | only when Load log is pressed | already manual |
| ~~`journalctl -n 200`~~ | ~~0.18 s wall, 0.06 s CPU~~ | replaced by the line above | n/a |
| ~~`journalctl -n 2000`~~ | ~~0.46 s wall, 0.31 s CPU~~ | replaced | n/a |
| bridge probe (enumeration + `pmc`) | ~10 s, small CPU | once at bring-up, and on a down→up transition | rare |
| camera probe (`v4l2-ctl`) | ~1 s, small CPU | same | rare |
| gdm / desktop | **large** — see [`igpu_graphics_separation.md`](igpu_graphics_separation.md) | until turned off | yes, and the UI has a toggle |

## What was changed as a result

- **The app writes a plain log file** (`results/app_host<N>.log`, one generation rotated), and the
  UI tails it. Reading it went from 0.18 s wall / 0.06 s CPU to unmeasurable — the same text for
  ~60× less disturbance. Note `StandardOutput=append` REPLACES journal capture: the app's output
  is in the file, and `journalctl` shows only systemd's start/stop lines.
- **No log timer at all.** There was a 5 s auto-refresh; it is gone. A periodic read is a periodic
  disturbance whether or not anyone is looking at the output, and a log is read when something has
  gone wrong — a moment a person recognises and a timer cannot.
- **Reading the log is refused while the benchmark driver is capturing**, enforced by the *server*
  and not only by a greyed-out button. A rule that lives only in the browser is one reload away
  from not existing.

## A note on "averages are the wrong lens" — half right

That was the reasoning that motivated all of this: a burst makes a tail, an average hides it. It is
sound, and it is why `journalctl` had to go (0.2 s of CPU and disk every 5 s).

But it led me to the wrong culprit. I predicted the 5 s probe would dominate because it is bursty,
and the isolation says it does not: the *continuous, unglamorous* SSH stream costs more on p50 and
p99 than the burst does. Both intuitions have a place — bursts own `max`, steady load owns the
middle of the distribution — and only measuring told them apart.
