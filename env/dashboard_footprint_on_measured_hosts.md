# What the dashboard costs the machine it is measuring

The lab's premise is that a measured host runs the app and as close to nothing else as possible.
The dashboard reaches into every host over SSH, so it is part of "everything else" and has to be
measured rather than assumed negligible.

Measured on an IGX Thor T7000, 2026-08-03.

## The A/B: dashboard attached vs stopped

Four cold-start runs, `--source sim --sim-transport memory` at 1920×1080 @60, 3000 samples each
after a 10 s settle. Order **A, B, B, A** — quiet, attached, attached, quiet — so a linear drift
in the machine (thermal, clocks) cannot masquerade as the effect.

"Attached" is the dashboard doing what it normally does: one long-lived `tail -f` per host, plus
the 5-second `nvidia-smi` status poll. **No log reading, no benchmark driver** — this is the
resting footprint, not the worst case.

| statistic | quiet (2 runs) | attached (2 runs) | Δ | separation |
|---|---|---|---|---|
| photon→memory p50 | 0.077, 0.088 | 0.084, 0.095 | +0.007 ms | overlaps |
| photon→memory p99 | 0.129, 0.134 | 0.135, 0.146 | +0.009 ms | clean |
| frame prep p50 | 0.413, 0.533 | 0.523, 0.725 | +0.151 ms | overlaps |
| frame prep p99 | 1.290, 1.421 | 1.438, 1.750 | +0.238 ms | clean |
| **critical compute p50** | 0.383, 0.418 | 0.495, 0.551 | **+0.123 ms (+30%)** | **clean** |
| **critical compute p99** | 1.259, 1.282 | 1.324, 1.506 | **+0.145 ms (+11%)** | **clean** |
| **critical compute max** | 1.491, 1.690 | 1.844, 2.830 | **+0.747 ms (+47%)** | **clean** |

"Clean" means every quiet run beat every attached run — no overlap between the two conditions.

**What this does and does not establish.** Two runs per condition is not a distribution, and the
right response to a 2v2 result is caution. But the ordering is perfect on five of seven statistics,
the direction is the same on all seven, and it matches the mechanism: a periodic burst of CPU
(nvidia-smi, sshd) contends with the critical thread and lands in the tail. Frame prep's p50 spread
*within* the quiet condition (0.413 vs 0.533) is as large as the between-condition gap, so that row
says nothing on its own. Compute's does not: its quiet runs agree to 0.035 ms while the gap is
0.123 ms.

Treat **~0.1 ms on compute p50 and ~0.15 ms on p99** as the working figure, and re-measure with
more repeats before quoting it.

## Everything that touches the device, and what it costs

| Process | Cost on the device | When | Avoidable? |
|---|---|---|---|
| The app itself | the measurement | always | no — it is the subject |
| `tail -f` on the metrics file | ~0, one long-lived process | continuously while the dashboard runs | only by stopping the dashboard |
| `nvidia-smi` status poll | 0.03 s wall, 0.02 s CPU | **every 5 s, always** | yes — see options |
| `tail -n 200` on the app log | below `/usr/bin/time`'s resolution | only when Load log is pressed | already manual |
| ~~`journalctl -n 200`~~ | ~~0.18 s wall, 0.06 s CPU~~ | replaced by the line above | n/a |
| ~~`journalctl -n 2000`~~ | ~~0.46 s wall, 0.31 s CPU~~ | replaced | n/a |
| bridge probe (enumeration + `pmc`) | ~10 s, small CPU | once at bring-up, and on a down→up transition | rare |
| camera probe (`v4l2-ctl`) | ~1 s, small CPU | same | rare |
| gdm / desktop | **large** — see `env/igpu_graphics_separation.md` | until turned off | yes, and the UI has a toggle |

### Why averages are the wrong lens

`journalctl -n 200` every 5 s was ~1.2% of a core. As an average that is ignorable, and for a
throughput benchmark it would be. It is not ignorable here because it arrives as a **burst**:
0.2 s of CPU and disk, then nothing, then again. A burst is the shape that produces a tail, and p99
and max are what this lab reports — the mean barely moves while the number anyone quotes gets
worse. The A/B above is that effect, visible.

## What was changed as a result

- **The app writes a plain log file** (`results/app_host<N>.log`, one generation rotated), and the
  UI tails it. Reading it went from 0.18 s wall / 0.06 s CPU to unmeasurable — the same text for
  ~60× less disturbance. journald still has a copy; it is simply not what gets read back.
- **No log timer at all.** There was a 5 s auto-refresh; it is gone. A periodic read is a periodic
  disturbance whether or not anyone is looking at the output, and a log is read when something has
  gone wrong — a moment a person recognises and a timer cannot.
- **Reading the log is refused while the benchmark driver is capturing**, enforced by the *server*
  and not only by a greyed-out button. A rule that lives only in the browser is one reload away
  from not existing.

## Options for the 5-second poll, which is the one that is always on

It drives live GPU utilisation and the clock-lock state — including the UNLOCKED flag that tells
you a result is not comparable — so it is not free to delete.

1. **Leave it.** Accept ~0.1 ms on compute p50. Fine for demos and for A/B comparisons, where both
   sides carry the same overhead and it cancels.
2. **Pause it while the benchmark driver captures.** The driver already knows when it is
   measuring; the live charts are not being read during a scripted run anyway. This is the change
   I would make — it costs the demo nothing and removes the overhead from exactly the numbers that
   get published.
3. **Widen it to 30 s during a run.** Keeps the clock-lock flag alive at a twelfth of the
   disturbance.
4. **Stop the dashboard entirely** and read the run afterwards with `scripts/span_report.py`.
   This is what the quiet runs above did, and it is the right answer for a number that has to be
   defensible on its own rather than against another number from the same lab.

None of these is implemented yet: the measurement came first, and which one to take is a call
about what the numbers are for.
