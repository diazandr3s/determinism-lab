# The "bridge latency accumulation" is clock drift. There is no backlog.

Measured 2026-07-28. **This supersedes `hsb_transport_power_cycle.md`, which concluded the sensor
bridge was buffering ~20 frames. That conclusion was wrong.** Nothing was queued anywhere.

## What is actually happening

`photon→memory` is computed as `t1 − t0`, where `t0` is stamped by the **FPGA's clock** and `t1` by
the **host's clock**. Subtracting two clocks only measures elapsed time if the clocks agree.

They are aligned once, at startup, by `wait_for_ptp_convergence()`. After that **nothing keeps them
aligned**, and two free-running crystals never tick at exactly the same rate. The difference is
measured in parts per million, and 1 ppm is 1 µs per second — **86 ms per day**.

So `t1 − t0` = true photon→memory **+ however far the clocks have drifted apart since they were last
synchronised**. Over days, the second term dominates completely.

A power cycle "fixes" it because it re-synchronises the clocks, not because it drains a queue.

## The evidence

The camera emits frames at a fixed rate. Between two frames the FPGA clock advances by Δt0 and the
host clock by Δt1. If the clocks tick at the same rate, Δt1/Δt0 = 1 exactly — *however large t1−t0
happens to be*. So the ratio separates a real delivery delay (ratio = 1) from drift (ratio ≠ 1).

This needs no new instrumentation: `t0` and `t1` are already in every run file.
`scripts/clock_ratio.py` computes it.

| run | host/FPGA ratio | observed change in `t1−t0` | predicted by drift alone |
|---|---|---|---|
| T7000, 108 min | +1.343 ppm | +8.714 ms | **+8.714 ms** |
| Mini, 113 min | +2.571 ppm | +17.375 ms | **+17.375 ms** |
| Mini, 48 min | +0.647 ppm | +1.858 ms | **+1.858 ms** |
| T7000, 10 min (post power cycle) | +0.359 ppm | +0.210 ms | **+0.210 ms** |

Exact, to three decimals, in every run. Not "consistent with" — *equal to*.

At +1.343 ppm the T7000 accumulates **116 ms/day**; the Mini at +2.571 ppm accumulates **222 ms/day**.
Three days of bridge uptime therefore produces a few hundred milliseconds of apparent latency with
the bridge behaving perfectly. That is the observed ~330 ms.

Drift also goes the other way: run `20260727_084728` measured **−0.574 ppm**, and its `t1−t0`
*decreased* over the run. A backlog cannot shrink while frames keep arriving. This alone falsifies
the buffering explanation.

It also explains the impossible negative split: on the T7000 the accumulated offset had gone
negative, dragging `t1 − t0` (14.4 ms) *below* the bridge's own readout time (15.85 ms) and making
`tm → t1` come out at −1.3 ms.

## Why the earlier checks did not catch it

Two things were checked, and neither tests the thing that matters.

- **NIC PHC vs host `CLOCK_REALTIME` = −3 ns.** True, and irrelevant: that compares two clocks
  *inside the host*. It says nothing about the FPGA.
- **`FPGA_PTP_OFM` < 10 µs.** True, and irrelevant for a different reason: it is a **one-time gate at
  startup**, checked before the run begins. It says the clocks *were* aligned, not that they *stay*
  aligned. Warm restarts skip it entirely.

The measurement that matters is FPGA-vs-host **continuously, during the run**, and nothing was doing
it. The ratio test does it retrospectively from data we already had.

## What survives

- **Preparation, critical compute and AI are unaffected.** All three are differences between two
  host stamps taken by our own operators in one clock domain. No cross-domain arithmetic, no drift.
  The headline determinism results do not depend on any of this.
- **Photon→memory is unusable as an absolute latency** until the clocks are disciplined. Its
  *short-window* behaviour is still meaningful — over a minute, drift contributes microseconds.

## What to do

1. **Discipline the clocks, or stop reporting the span as latency.** Either run continuous PTP so
   the FPGA stays locked to the host, or subtract the measured drift, or report photon→memory only
   over windows short enough for drift to be negligible.
2. **Show clock health on the dashboard.** The ratio is computable live from the same stream. A
   host whose clocks are 2 ppm apart should say so, because every photon→memory number it reports is
   accumulating error.
3. **Fix the existing warning.** The dashboard currently says "SENSOR BRIDGE BUFFERING — power
   cycle". The advice happens to work (a power cycle re-syncs the clocks) but the explanation is
   wrong and would send someone hunting a queue that does not exist.
4. **Do not send the bridge team a backlog report.** There is no bridge defect here. The one
   question still worth asking them is what `received_s/ns` marks on the RoCE receiver versus the
   sockets receiver, since the two differ by ~4 ms in a way drift does not explain.

## Method note

Three separate wrong conclusions were reached before this one: a static buffer, a growing backlog,
and a plateau (that last one an artefact of a stale-file bug in the soak script). Each was
*plausible* and each was built on `t1 − t0` alone. The discriminator — comparing frame *intervals*
in the two clock domains — cost one short script and used data already on disk. It should have been
the first thing tried, not the fourth.
