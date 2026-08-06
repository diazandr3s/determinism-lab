# How each span is measured, per stage and per platform — and where it is wrong

> **Status: superseded in implementation detail.** This document records the 2026-07-28
> investigation. The stamp-location table and absolute-latency conclusions below are historical,
> not current contracts. The repository now inserts `ArrivalStampOp` after every receiver, measures
> host durations with `CLOCK_MONOTONIC`, projects `tf`/`t2` onto the paired `t1` epoch anchor, and
> keeps every HSB `t1-t0` observation experimental even with PTP evidence. Use the
> [native application contract](../../src/apps/critical_path/README.md) and
> [catalog](../../catalog/catalog.json) for current interpretation.

## Current measurement contract

The current comparison and deadline metric is **Critical Host Path**, `t2 - t1`: the complete
same-host-monotonic-clock interval from the post-receiver observation to the synchronized critical
result. It is the value to compare across devices, applications, and determinism knobs when the
result bundle qualifies it as comparison-grade.

The `tf` stamp is taken after asynchronous frame-preparation work is enqueued; it is not a CUDA
completion event. Consequently, `tf - t1` (Receiver → Prep Enqueue) and `t2 - tf` (Prep Enqueue →
Result) are experimental hand-off diagnostics. The first does not prove preparation completed, and
the second can contain pending preparation plus the critical kernel/readback. Neither is an
independent completed-preparation or kernel-only measurement.

AI timing is accepted-work evidence inside a topology-local role. The single-process boundary is
before the local workload, while the distributed boundary is after UCXX receive and cannot account
for upstream sender or in-flight network drops. Distributed AI is therefore experimental and must
not be compared with single-process AI as end-to-end branch latency.

Written 2026-07-28, prompted by Zhijin asking the right question: **how can photon→memory be 12–14 ms
when the FPGA readout alone is ~16 ms?** It cannot. Chasing it found a real inconsistency, described
at the end.

## The historical stamps (obsolete)

Five timestamps per frame. Three come from the sensor bridge via Holoscan metadata; two are taken
by our own operators with `clock_gettime(CLOCK_REALTIME)` on the host.

| stamp | who takes it | clock | source |
|---|---|---|---|
| `t0` | sensor bridge FPGA | FPGA PTP | metadata `timestamp_s/ns` |
| `tm` | sensor bridge FPGA | FPGA PTP | metadata `metadata_s/ns` — hololink: *"Time the metadata block itself was emitted"* |
| `t1` | the receiver operator | host `CLOCK_REALTIME` | metadata `received_s/ns` |
| `tf` | our `PrepStampOp` | host `CLOCK_REALTIME` | `prepared_s/ns` |
| `t2` | our `InstrumentationOp` | host `CLOCK_REALTIME` | taken inline |

At the time of this experiment `tm` was decoded but not written to the record, which is why the
inconsistency sat unnoticed. Wire v3 now carries `tm` as its eighth 64-bit field and the dashboard
can validate the readout/transmit split. This historical absence must not be read as the current
wire contract.

## The spans used in the historical investigation (obsolete names)

| span | arithmetic | crosses clock domains? |
|---|---|---|
| Photon → memory | `t1 − t0` | **yes** — FPGA PTP vs host CLOCK_REALTIME |
| “Frame preparation” | `tf − t1` | no — both host; actually ends at asynchronous enqueue |
| “Critical compute” | `t2 − tf` | no — both host; includes pending preparation, not kernel-only |
| AI workload | `ai_latency_ns` | no — topology-local accepted-work duration |

Only photon→memory crosses source and host clock domains. That explains the inconsistency studied
below, but same-clock arithmetic alone does not make an asynchronous component boundary
comparison-grade or make different AI topology endpoints equivalent.

`t2` is taken after `cudaStreamSynchronize` by default, so it means *result resident on the host*
rather than *kernel dispatched*. `--no-result-sync` deliberately does not enqueue the D2H copy and
stamps a downstream dispatch observation; the result is unavailable and the entire row is invalid
for comparison.

## Per platform

| | T7000 | Mini | Spark |
|---|---|---|---|
| Front-end | HSB → RoCE (RDMA, ConnectX-7) | HSB → UDP sockets (`LinuxReceiverOp`) | USB webcam (V4L2) |
| `t0`, `tm` | from the bridge | from the bridge | **absent** — no bridge, `t0 = 0` |
| `t1` | `RoceReceiverOp` stamps `received_s/ns` | `LinuxReceiverOp` stamps `received_s/ns` | our `ArrivalStampOp`, host clock |
| Photon → memory | reported | reported | **not available**, and the dashboard says so rather than inventing one |
| Preparation `tf−t1` | CSI unpack → optical black → demosaic | same | format-convert only (the webcam delivers RGBA) |
| Critical host path | same `t2−t1` contract | same `t2−t1` contract | same `t2−t1` contract |
| AI | pre-workload entry in single-process; post-UCXX entry in distributed | same topology rule | same topology rule |

The complete critical host path has one same-clock arithmetic contract on all three machines, but
CoE currently moves its `t1` start after fused CSI conversion and is therefore cross-transport
experimental. The two `tf`
components use the same arithmetic but remain experimental because the boundary is asynchronous.
AI endpoints are consistent within a topology, not across topologies. This distinction was missing
from the original interpretation below.

## The inconsistency

The app also logs the split of photon→memory at the bridge's own end-of-frame stamp:
`readout(t0→tm)` and `xmit+host(tm→t1)`. Measured today, same bridge, same 4K60 mode, minutes apart:

| | `t1 − t0` | `t0 → tm` | `tm → t1` | coherent? |
|---|---|---|---|---|
| **Mini** (UDP sockets) | 18.52 ms | 15.85 ms | **+2.67 ms** | yes: 15.85 + 2.67 = 18.52 |
| **T7000** (RoCE) | 14.4–14.6 ms | 15.85 ms | **−1.3 ms** | **no** |

A negative `tm → t1` says the host had the frame **1.3 ms before the bridge emitted the
end-of-frame metadata block**. That cannot be true.

So Zhijin's arithmetic was right: photon→memory should be **at least** the readout time. The Mini's
18.5 ms is exactly that (15.85 readout + 2.67 to reassemble UDP in user space) and is believable.
The T7000's 14.4 ms is **below the readout floor** and is not.

### What was ruled out

- **Host clock domain.** The RoCE NIC's PTP hardware clock (`ptp1`, the one `roceP4p3s0f1` uses) is
  **−3 ns** from `CLOCK_REALTIME`. Not a host-side offset.
- **FPGA PTP servo.** `wait_for_ptp_convergence()` requires the FPGA's offset-from-master under
  10 µs on six consecutive reads before the app measures anything. 1.3 ms is 130× that.
- **The bridge.** Both hosts report the *same* `t0 → tm` constant of 15848.6 µs, so the bridge is
  telling both the same story. Only the host-side `received` stamp differs.

### What is left

The `received_s/ns` stamp on the **RoCE path** does not mean the same thing as on the sockets path.
Plausibly `RoceReceiverOp` signals frame-complete on the last RDMA data write, which the FPGA issues
progressively during readout, whereas the metadata block is emitted afterwards — so "received"
genuinely can precede `metadata_s`, and `t1 − t0` on that path is *not* photon→memory. It is
something closer to "last data byte written", which is a different and smaller quantity.

Unresolved, and a good question for the sensor-bridge team.

## What this does and does not invalidate

**Invalidated: the absolute photon→memory value on the T7000.** Do not quote 14 ms as
glass-to-algorithm latency. The Mini's number is self-consistent and can be quoted with the caveat
that it is the bridge's, not the machine's.

**Not invalidated: the ~330 ms backlog finding.** At 330 ms the split was readout 15.85 ms plus
`tm → t1` of **+314 ms** — the right sign, and twenty frame periods of excess that no stamping
subtlety accounts for. The *relative* collapse from 330 ms to ~14 ms after a power cycle is real.
What is not trustworthy is the ~14 ms baseline it fell to.

**Unaffected by the source/host clock inconsistency: the complete critical host path and local
host-side observations.** That statement is only about clock arithmetic. The current contract
separately marks the two `tf` components experimental and distributed AI non-comparable with the
single-process endpoint. The headline determinism result uses `t2-t1`, not either component alone.

## Actions

- The dashboard's bridge-buffering warning triggers above one frame period. Given the T7000 path
  reads ~1.3 ms low, the threshold still works for its purpose (catching 20× excursions) but should
  not be read as precise.
- `tm` should be carried in the wire record, not only the console line. Had the dashboard shown the
  readout/transmit split, a negative component would have been obvious immediately instead of
  surviving a day of measurements.
- Ask the bridge team what `received_s/ns` marks on the RoCE receiver versus the sockets receiver.
