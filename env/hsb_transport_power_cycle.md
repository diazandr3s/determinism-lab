# Photon→memory was 20–30× too high, and a bridge power cycle fixed it

Measured 2026-07-28, after Zhijin power-cycled the sensor bridge. Both bridge hosts, cold start
(full FPGA reset + PTP re-convergence), ROI kernel, no AI, clocks locked, 2000 samples each.

## Before and after

| | photon→memory p50, before | after | |
|---|---|---|---|
| **T7000** (RoCE) | ~305 ms | **9.85 ms** | 31× |
| **Mini** (UDP sockets) | ~206–214 ms | **10.23 ms** | 20× |

Full spans after the power cycle:

| host | span | n | p50 | p99 | max | std |
|---|---|---|---|---|---|---|
| T7000 | photon→memory | 2000 | 9.848 | 10.072 | 10.169 | 0.112 |
| | frame preparation | 2000 | 1.250 | 2.209 | 2.862 | 0.295 |
| | critical compute | 2000 | 0.255 | 0.507 | 0.942 | 0.070 |
| Mini | photon→memory | 2000 | 10.230 | 13.733 | 29.922 | 0.758 |
| | frame preparation | 2000 | 1.024 | 1.963 | 5.882 | 0.249 |
| | critical compute | 2000 | 1.621 | 1.931 | 2.431 | 0.133 |

Zero frames dropped on the T7000, one on the Mini; both 0.0% over the 16.67 ms budget.

## Why the new numbers are the believable ones

~10 ms is what photon→memory *should* be. `t0` is stamped by the FPGA at frame start and `t1` on
the host at end-of-frame, so the span is essentially sensor readout plus transport — and a 4K
frame at 60 fps takes most of a 16.67 ms period to read out. Landing just under the frame period
is the physically sensible answer.

The old numbers were not. 305 ms is **more than eighteen frame periods**: the bridge was handing
over frames it had captured eighteen frames ago. The tell was the standard deviation — 305 ms with
std 0.086 is not a slow path, it is a *full queue* being drained at exactly the rate it fills. A
genuinely slow transport jitters; a saturated buffer does not. The same signature appears on the
Mini's older 206–214 ms.

So this was a steady-state backlog inside the bridge, established at some point and held
indefinitely, not a per-frame cost. A power cycle empties it. Nothing in the host software could
have found this: every host-side span was healthy the whole time, and the pipeline never dropped a
frame, because it was being fed at exactly 60 fps — just eighteen frames late.

## What to do about it

**Treat photon→memory as a bridge health check, not just a number to report.** It is the only span
that can reveal this class of fault, and it does so unambiguously: anything above ~one frame period
means the bridge is buffering, however healthy everything downstream looks. A demo could otherwise
be given with a third of a second of hidden latency and every other number on screen looking
perfect.

Two follow-ups worth doing:

- **Find out what puts it there.** Unknown whether the backlog builds over uptime, or is triggered
  by a specific event (a receiver that stops reading, an expander reconfiguration, a host that
  disappears mid-stream). Both hosts had it simultaneously, which points at the bridge rather than
  either host. Worth a question to the sensor-bridge team alongside the CoE report in
  `capture_paths_and_hsb_findings.md`.
- **Watch whether it creeps back.** If it re-accumulates over hours or days, the demo needs a
  bridge power cycle in its setup checklist, and the dashboard should warn when the span exceeds a
  frame period rather than merely displaying it.

## Caveat

`metrics_wire.hpp` already notes that `t0` in absolute terms is bench-unreliable, because it
depends on PTP convergence between the FPGA and the host. A constant PTP offset would look exactly
like a constant transport latency. That is *not* what this was — a clock offset would not have been
cleared by power-cycling the bridge and re-converging PTP to a similar state, and would not have
shown the same magnitude on two hosts with different receivers and different PTP paths. But it is
the reason this span should be read as an order-of-magnitude health indicator rather than a
precise figure.
