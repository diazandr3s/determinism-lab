# The sensor bridge accumulates delivery latency, and only a power cycle clears it

Measured 2026-07-28. Zhijin power-cycled the bridge at **11:20** after it had been running for a
few days. This is what was on either side of that, and what a subsequent soak did and did not
establish.

**Read the "what this does not establish" section before quoting any of it.** Two earlier drafts of
this document asserted mechanisms the data did not support; what follows is what survived.

## The observation

| | photon→memory p50 | when |
|---|---|---|
| T7000, after days of bridge uptime | **~330 ms** | up to 11:07 |
| — power cycle at 11:20 — | | |
| T7000, ~1 h 45 later | **9.85 ms** | 13:03, n=2000 |
| T7000, ~3 h later (fresh cold start) | **12.1 ms** | 14:20, n=2000 |

~10 ms is what this span should be. `t0` is stamped by the FPGA at frame start and `t1` on the
host at end-of-frame, so it covers sensor readout plus transport, and a 4K frame at 60 fps takes
most of a 16.67 ms period to read out. 330 ms is about **twenty frame periods** — the bridge
handing over frames it captured twenty frames ago.

Nothing downstream can see this. Every host-side span stays healthy, no frames are dropped, and
the pipeline runs at a full 60 fps. It is simply late. A demo given in that state carries a third
of a second of hidden glass-to-algorithm latency with every other number on screen looking
perfect — which is why the dashboard now warns above one frame period.

## A software reset does not clear it. Only a power cycle does.

This is the sharpest thing measured today, and it is the one to lead with when reporting.

At **10:57**, before the power cycle, the T7000 was cold-started: a full `hololink->reset()` of the
FPGA followed by PTP re-convergence, which is the strongest remedy the host has. It came up and
read **330 ms** immediately and stayed there for the ten minutes it ran. The power cycle at 11:20
brought it to ~10 ms.

So the state lives somewhere a host-initiated FPGA reset does not reach, and no amount of
restarting anything on our side will recover it.

## It is not a clock artifact

Worth checking properly, because it decides whether there is anything to report at all. `t0` comes
from the FPGA and `t1` from the host, so **a constant PTP offset between the two clocks is
indistinguishable from a constant transport latency** by looking at the span alone. Both give a
large, very stable `t1 − t0`; both would be cleared by a power cycle and re-convergence.
`metrics_wire.hpp` warns that `t0` in absolute terms is bench-unreliable for exactly this reason.

The discriminator is that the app verifies the offset before measuring.
`wait_for_ptp_convergence()` polls the FPGA's offset-from-master register (`FPGA_PTP_OFM`) and
refuses to proceed until `|offset| < 10 µs` on six consecutive reads; "PTP converged." in the log
means that gate passed.

```
2026-07-28T01:15:30   PTP converged.          <- offset from master verified < 10 us
2026-07-28T01:16:08   photon->memory p50 304.888 ms  std 0.086  (n=2000)
```

A clock explanation needs the timebase wrong by **30,000×** what had just been verified. It is real
latency.

(Warm restarts log "Skipping reset (fast restart); assuming PTP already converged" and skip the
gate, so this evidence has to come from cold starts. It does.)

## The soak: a rate, and why it does not add up

`scripts/transport_soak.py` sampled the span every 5 minutes against a run started at 14:20, about
three hours after the power cycle:

```
elapsed   p50     p99
0.00h    12.0    12.3
0.17h    12.1    12.3
0.33h    12.1    12.3
0.50h    12.2    12.4
0.67h    12.2    12.5
0.84h    12.2    12.5
```

Monotone, against a per-sample std of 0.11 — so the rise from 12.0 to 12.2 is real and not noise.
That is roughly **0.25–0.35 ms/hour**, and the last four samples are flat at 12.2.

**This rate cannot explain the 330 ms.** 0.3 ms/h is ~7 ms/day; three days is ~20 ms, not 330. So
the accumulation is *not* a smooth linear creep, and one of these must be true:

- the rate accelerates with accumulated latency, or
- most of the 330 ms arrives in **steps** tied to events rather than to elapsed time — a stall, a
  receiver that stops reading, an expander reconfiguration, a host disappearing mid-stream — and
  the slow creep seen here is a minor component, or
- it depends on something not varied in this window (both cameras streaming, a particular
  transport, load).

Fifty minutes is also not enough to tell a plateau at 12.2 from a slower climb. A longer soak is
the only way to separate these, and it is the single most useful thing to bring the bridge team.

## What this does not establish

- **Not confirmed as bridge-wide.** An earlier draft claimed both hosts showed it simultaneously,
  pointing at the bridge rather than either host. **That was wrong.** At 10:49, before the power
  cycle, the Mini read **11.7 ms** while the T7000 was at 330 ms. Whatever accumulates was, at that
  moment, specific to one host's path — different camera port, different receiver (RoCE vs UDP
  sockets), different history of restarts. Which of those matters is unknown.
- **The mechanism is unknown.** "Buffering" is an inference from the magnitude being a clean
  multiple of the frame period and from the standard deviation (330 ms with std 0.086 is a full
  queue draining at the rate it fills, not a slow path, which would jitter). It is a good
  inference. It is not a measurement of a queue.
- **The readout/transmit split is not reconciled.** The app logs `readout(t0→tm) = 15848.6 µs`
  constant on both hosts, which is larger than the whole 9.85 ms `t1−t0` measured after the power
  cycle. Those cannot both be right; `metadata_s/ns` is suspect. Worth resolving before quoting
  either number to the bridge team.

## What to do about it

**Treat photon→memory as a bridge health check, not just a number to report.** It is the only span
that reveals this, and it does so unambiguously: above ~one frame period the bridge is buffering,
however healthy everything downstream looks. The dashboard warns automatically now.

**Power cycle the bridge before a demo.** Not a restart, not a cold start — a power cycle. And
expect it to come back.

For the bridge team, the report worth sending is: it accumulates over uptime and reaches ~20 frame
periods; a host-initiated FPGA reset does not clear it and a power cycle does; it is not a PTP
artifact and here is the gate that proves it; the measured creep at ~0.3 ms/h does not account for
the total, so what event-driven step are we missing? That last question is the useful one.
