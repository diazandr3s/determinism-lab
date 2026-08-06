# The "bridge latency accumulation" is clock drift. There is no backlog.

> **CAVEAT ADDED 2026-07-28, LATER THE SAME DAY — READ THIS FIRST.**
>
> The ratio test below **cannot distinguish clock drift from genuinely growing latency.** If the
> host clock runs fast by rate r, `Δt1/Δt0 = 1+r`. If the clocks agree perfectly but the delivery
> latency grows linearly at rate r, `Δt1/Δt0 = 1+r` as well. Identical signature. The test measures
> *the rate at which `t1−t0` grows*, which is a real and useful quantity, but it does **not** name
> the cause — and this document names the cause.
>
> It matters because PTP turns out to be **running and healthy on the T7000**: `hsb-ptp4l` is grand
> master and `hsb-phc2sys` is locked with a ~16 ns offset. Earlier text here said PTP was inactive;
> that was wrong, and came from checking the unit names `ptp4l`/`phc2sys` when ours are
> `hsb-ptp4l`/`hsb-phc2sys`. With the host chain disciplined, the drift explanation is weaker than
> stated below, and a genuinely growing delivery latency is back in contention.
>
> **The decisive test, not yet run:** sample the FPGA's offset-from-master register
> (`FPGA_PTP_OFM`) periodically *during* a run and compare it against `t1−t0` over the same window.
> If the offset stays small while `t1−t0` grows, the clocks agree and the growth is real latency.
> If the offset grows in step, it is drift. The app already reads this register once at startup;
> it needs to read it continuously. Until that is done, treat everything below as **the measured
> growth rate plus an unproven attribution**.
>
> What survives the clock analysis: `readout` (`tm−t0`) is FPGA-only and drift-free; host-side
> durations are single-domain and unaffected by source/host clock drift; and one run measured a
> *negative* rate, which a simple monotonic backlog still cannot explain. A later instrumentation
> review separately established that the two `tf` components are asynchronous diagnostics and
> distributed AI has a different entry boundary; qualified comparison uses `t2-t1`.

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

- **Host-side durations are unaffected by this clock drift.** They use local host timing and no
  source/host cross-domain arithmetic. This says nothing about boundary equivalence: the current
  contract treats the two `tf` components as experimental and distributed AI as topology-local.
  The headline qualified determinism metric is the complete `t2-t1` Critical Host Path.
- **Photon→memory is unusable as an absolute latency** until the clocks are disciplined. Its
  *short-window* behaviour is still meaningful — over a minute, drift contributes microseconds.

## What the number really is

Wire v3 carries `tm` — the bridge's own end-of-frame stamp — which splits photon→memory into a part
that cannot drift and a part that is nothing but drift:

| component | stamps | clock | drift-free? |
|---|---|---|---|
| **readout** `tm − t0` | FPGA → FPGA | one | **yes** |
| **transmit** `t1 − tm` | FPGA → host | two | no |

Measured on the T7000 immediately after a cold start (PTP freshly converged):

```
readout   (tm-t0)  p50 15.85 ms   std 0.00      <- drift-free, and exactly constant
transmit  (t1-tm)  p50 -0.07 ms   std 0.11      <- ~zero, as it should be
photon->memory     p50 15.78 ms
```

**So the true photon→memory is ~15.8 ms, and it is almost entirely sensor readout.** That is what
the arithmetic demanded all along: the span cannot be less than the readout it contains. The 12 ms
and 14 ms figures were the readout with accumulated *negative* clock offset subtracted from it.

`readout` has **std 0.00** — the FPGA reads a 4K frame out in exactly the same time every frame,
which is what you would expect of dedicated hardware and is a good sign the stamps are sound.
`transmit ≈ 0` says the bridge streams during readout rather than buffering a whole frame first, so
the frame lands in host memory essentially as readout completes.

## Compensating for the drift

Three levels, cheapest first. All three are honest; they differ in what they can recover.

**1. Report what cannot drift, and separate what can. (Done.)** `readout` is exact and needs no
correction. `transmit` is where all the clock error lands, so it doubles as the drift gauge:
physically it must be ≥ 0 and small, so a negative or growing `transmit` *is* the skew, visible
directly. Nothing is fudged and nothing is hidden.

**2. Remove the rate. (Ready to do.)** The measured ppm predicts the accumulating error exactly —
that is the whole finding — so `corrected(τ) = observed(τ) − ppm × (τ − τ_start)` holds
photon→memory flat within a run. This fixes *growth*. It cannot fix the constant offset the run
inherited, because a frequency ratio says nothing about where the clocks were set.

**3. Anchor the offset.** For an absolute number you need one moment when the offset is known.
Options, in order of preference:

- **Discipline the clocks continuously.** Run PTP so the FPGA stays locked to the host instead of
  being aligned once and left to free-run. This is the actual fix; everything else is
  compensation. Note `ptp4l`/`phc2sys` are currently **inactive** on these hosts, so whatever
  alignment happens today is hololink's one-shot at startup.
- **Measure the offset by round trip.** Read an FPGA clock register bracketed by host stamps
  (`t_a`; read; `t_b`), giving offset ≈ `fpga − (t_a+t_b)/2` with uncertainty `(t_b−t_a)/2` — the
  same trick NTP and PTP use. Needs a readable FPGA time register; worth checking hololink for one.
- **Anchor on physics.** `transmit` cannot be negative. Its minimum over a window is therefore an
  upper bound on how far the host clock has run ahead, which is a usable correction that needs no
  new hardware access at all.

Until one of those is in place, quote **readout** as the sensor number and photon→memory only from a
freshly synced run.

## What to do next

1. ~~Show clock health on the dashboard~~ — **done**, live ppm and ms/day per host.
2. ~~Fix the "SENSOR BRIDGE BUFFERING" warning~~ — **done**, replaced by the clock-drift pill. The
   old advice worked (a power cycle re-syncs the clocks) but the explanation was wrong, and wrong
   explanations send people hunting queues that do not exist.
3. ~~Carry `tm` in the wire record~~ — **done**, wire v3.
4. Decide on compensation level 2 or 3 above.
5. **Do not send the bridge team a backlog report.** There is no bridge defect here. The question
   still worth asking is what `received_s/ns` marks on the RoCE receiver versus the sockets
   receiver, since those differ in a way drift alone does not explain.

## Method note

Three separate wrong conclusions were reached before this one: a static buffer, a growing backlog,
and a plateau (that last one an artefact of a stale-file bug in the soak script). Each was
*plausible* and each was built on `t1 − t0` alone. The discriminator — comparing frame *intervals*
in the two clock domains — cost one short script and used data already on disk. It should have been
the first thing tried, not the fourth.
