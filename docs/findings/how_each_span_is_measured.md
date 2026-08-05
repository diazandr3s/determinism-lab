# How each span is measured, per stage and per platform — and where it is wrong

Written 2026-07-28, prompted by Zhijin asking the right question: **how can photon→memory be 12–14 ms
when the FPGA readout alone is ~16 ms?** It cannot. Chasing it found a real inconsistency, described
at the end.

## The stamps

Five timestamps per frame. Three come from the sensor bridge via Holoscan metadata; two are taken
by our own operators with `clock_gettime(CLOCK_REALTIME)` on the host.

| stamp | who takes it | clock | source |
|---|---|---|---|
| `t0` | sensor bridge FPGA | FPGA PTP | metadata `timestamp_s/ns` |
| `tm` | sensor bridge FPGA | FPGA PTP | metadata `metadata_s/ns` — hololink: *"Time the metadata block itself was emitted"* |
| `t1` | the receiver operator | host `CLOCK_REALTIME` | metadata `received_s/ns` |
| `tf` | our `PrepStampOp` | host `CLOCK_REALTIME` | `prepared_s/ns` |
| `t2` | our `InstrumentationOp` | host `CLOCK_REALTIME` | taken inline |

`tm` is decoded but **not** written to the wire record — it only appears in the app's periodic
console line. That is why the inconsistency below sat unnoticed: it is invisible on the dashboard.

## The spans

| span | arithmetic | crosses clock domains? |
|---|---|---|
| Photon → memory | `t1 − t0` | **yes** — FPGA PTP vs host CLOCK_REALTIME |
| Frame preparation | `tf − t1` | no — both host |
| Critical compute | `t2 − tf` | no — both host |
| AI workload | `ai_latency_ns` | no — a duration, not a difference of stamps |

Only photon→memory crosses clock domains, which is exactly why it is the one that can be wrong
without anything looking broken.

`t2` is taken after `cudaStreamSynchronize` by default, so it means *result resident on the host*
rather than *kernel dispatched*. `--no-result-sync` stamps it right after the async copy is
launched; the two answer different questions and are not comparable.

## Per platform

| | T7000 | Mini | Spark |
|---|---|---|---|
| Front-end | HSB → RoCE (RDMA, ConnectX-7) | HSB → UDP sockets (`LinuxReceiverOp`) | USB webcam (V4L2) |
| `t0`, `tm` | from the bridge | from the bridge | **absent** — no bridge, `t0 = 0` |
| `t1` | `RoceReceiverOp` stamps `received_s/ns` | `LinuxReceiverOp` stamps `received_s/ns` | our `ArrivalStampOp`, host clock |
| Photon → memory | reported | reported | **not available**, and the dashboard says so rather than inventing one |
| Preparation `tf−t1` | CSI unpack → optical black → demosaic | same | format-convert only (the webcam delivers RGBA) |
| Critical / AI | identical everywhere — same operators, same stamps | | |

Preparation, critical compute and AI are measured identically on all three machines by construction:
they are the shared spine downstream of whatever ingest produced the frame. That is what makes the
cross-platform comparison mean something. **Photon→memory is the only span whose measurement
differs by platform, and it is the only one in question.**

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

**Unaffected: preparation, critical compute and AI.** Single clock domain, our own stamps, no
cross-domain arithmetic. The headline determinism result does not depend on any of this.

## Actions

- The dashboard's bridge-buffering warning triggers above one frame period. Given the T7000 path
  reads ~1.3 ms low, the threshold still works for its purpose (catching 20× excursions) but should
  not be read as precise.
- `tm` should be carried in the wire record, not only the console line. Had the dashboard shown the
  readout/transmit split, a negative component would have been obvious immediately instead of
  surviving a day of measurements.
- Ask the bridge team what `received_s/ns` marks on the RoCE receiver versus the sockets receiver.
