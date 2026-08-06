# The PTP servo is locked to nanoseconds. The frame timestamps drift anyway.

> **Superseded historical analysis.** The PTP trace and gain-step observations below remain useful,
> but later two-host evidence established the shared PTP-domain problem documented in
> [`ptp_two_hosts_one_bridge.md`](ptp_two_hosts_one_bridge.md). The gain step is now interpreted as
> a host-clock physical-response bound: it can rule against gross buffering in that run, but it is
> not exact photon-to-memory latency and does not by itself isolate sensor, exposure, transport, or
> receiver delay. Do not quote the original all-caps verdicts below as the current metric contract.

Measured 2026-07-28 on the T7000, RoCE, ROI kernel, no AI, no viewers, 32 min, 115,123 frames.
**This supersedes both `hsb_transport_power_cycle.md` (bridge buffering) and
`clock_drift_not_bridge_backlog.md` (host/FPGA clock drift). Both were wrong.**

## The measurement that settles it

`--ptp-monitor` samples the FPGA's offset-from-master register once a second *during* the run, so
the offset and the latency sit on one timeline:

```
 min |  t1-t0 ms |  PTP offset ns
   0 |   299.365 |              1
  10 |   319.863 |              2
  20 |   340.957 |              2
  30 |   361.434 |              2

over 30 min:  t1-t0 moved +62.068 ms
              PTP offset moved +0.000 ms   (full range 0.000 ms)
```

**The PTP servo is locked to 1–4 nanoseconds while photon→memory climbs 62 ms.** Whatever is
moving, it is not the FPGA's PTP clock relative to the host's.

Rate over the full run: **+35.03 ppm** = 126 ms/hour = **3.0 s/day**.

## Confirmed over three hours

Re-run at 177 minutes, 10,608 offset samples:

```
over 177 min:  t1-t0 moved +389.337 ms
               PTP offset moved +0.000 ms
offset over the whole window:  min -29 ns, max +29 ns
samples with |offset| > 1 us:  0
```

Rate steady at **~36.6 ppm** (132 ms/hour). photon->memory is now **685 ms** and still climbing
linearly. The PTP servo never left a +/-29 ns band.

## PROVEN: the frames are on time. Measured from the pixels, not the timestamps.

Every argument below is now superseded by a direct measurement. `--latency-probe` steps the
sensor's digital gain at a known host time; `roi_mean` (recorded per frame already) moves when the
change lands. That measures true end-to-end latency **without trusting any timestamp** -- which
matters, because the timestamp is the thing under suspicion. It is the hand-wave test, automated.

```
gain -> 8 |  31.9 ms | 1.9 frames | roi 292.2 -> 580.4
gain -> 4 |  22.4 ms | 1.3 frames | roi 587.3 -> 290.7
gain -> 8 |  22.1 ms | 1.3 frames | roi 293.2 -> 585.3
gain -> 4 |  29.7 ms | 1.8 frames | roi 586.3 -> 295.7
gain -> 8 |  31.1 ms | 1.9 frames | roi 292.1 -> 594.7

median 29.7 ms = 1.8 frames
```

**A real change at the sensor reaches host memory in under two frames, while photon→memory was
simultaneously reading ~690 ms.** A 23x separation, five for five.

Nothing is buffering. **The frames are on time; the timestamps are wrong.** The DRAM question is
moot -- whether or not the carrier has memory, it is demonstrably not holding video.

And the numbers reconcile exactly: the gain applies at the next frame boundary (up to 16.7 ms) plus
readout (15.85 ms) plus a negligible transport, which is the ~30 ms measured. True photon→memory is
therefore **~16 ms, essentially all sensor readout** -- exactly what Zhijin said at the start, when
he pointed out that a span containing a 16 ms readout cannot be 12 ms.

## Why it is almost certainly the timestamp, not the frames

Holding that latency as real frames in flight would require:

```
685 ms = 41.1 frames at 60 fps
one 4K frame (3840x2160, 16-bit container) = 16.6 MB
                                    -> 682 MB of buffering
```

And the host cannot be holding them either: the app's own frame pool is **8 blocks = 133 MB**
(`kPoolBlocks`). Forty-one frames do not fit in an eight-deep pool, and if the pool were being
overrun we would see `failed to create out_message` every frame -- which is the exact symptom that
pool depth was raised to fix, and it is not happening. Nothing in the chain has room for 41 frames.

Zhijin's point rules out the FPGA itself: **the CertusPro-NX has no on-chip memory unit** capable of
this. Its internal block RAM is on the order of a few megabits — well under 1 MB — which cannot hold
even *one* 16.6 MB frame, let alone 41. It streams pixels as it reads them out, which the
`transmit ≈ 0` measurement on a freshly-synced clock independently confirms.

> **GAP, NOW CLOSED BY THE PIXEL PROBE ABOVE — kept for the record.** "No on-chip memory" is not the same as "no memory on
> the board". If the HSB carrier has a **separate DRAM chip** — a 512 MB or 1 GB DDR3/DDR4 part
> beside the FPGA — then holding tens of frames becomes physically possible and **this entire
> elimination collapses**; buffering goes straight back to being the leading explanation.
>
> This has **not** been checked. It is the difference between a proven conclusion and a plausible
> one, and it is cheap to settle: look for a BGA package near the FPGA that is physically separate
> from it, and read the marking (DRAM is typically Micron `MT41K…`/`MT40A…`, Winbond, or Nanya), or
> check the board schematic/BOM for a DDR part. Until someone does, the timestamp explanation is
> *the best fit for the evidence*, not a fact.

Every other observation fits a frame-timestamp counter that the PTP servo does not discipline:

| observation | fits |
|---|---|
| PTP offset 1–4 ns while `t1−t0` grows | servo locked; the stamp comes from elsewhere |
| `tm − t0` constant to 0.1 µs (15.848 ms) | both stamps from the *same* undisciplined counter, so internally consistent |
| `hololink->reset()` + PTP re-converge does **not** clear it; a **power cycle** does | a free-running counter resets on power, not on a soft reset |
| one run measured a **negative** rate, `t1−t0` shrinking | a counter can run either side of true time; a queue cannot drain while frames keep arriving |
| `t1 − tm` went **negative** (−1.3 ms) earlier | the stamp had drifted past the host clock; a real transmit time cannot be negative |
| host-side spans (prep, compute, AI) unaffected throughout | they never touch this counter |

## What is not excluded

Frames genuinely queueing **host-side**, in the receiver or NIC path rather than on the FPGA. The
argument above rules out the *bridge* holding them; it does not rule out the *host* holding them.

Two things make it less likely: this run is the lightest configuration in the lab (ROI kernel, no
AI, no viewers), so a consumer-side backlog should be at its smallest here, not its largest; and
the measured rate varies from 0.36 to 35 ppm across runs, which is a wider range than a crystal's
temperature coefficient would explain but is quite plausible for a queue.

**The decisive test is physical and takes ten seconds:** wave a hand in front of the camera and
watch the live camera viewer. 365 ms is a third of a second — obvious to the naked eye. If the
image visibly lags, the frames really are late and the queue is host-side. If it tracks your hand
instantly, only the timestamp is late.

## Exact definitions, from hololink's own headers

Quoted rather than paraphrased, because a report to another team should use their words:

| field | hololink's comment (`module/frame_metadata.hpp`) | our name |
|---|---|---|
| `timestamp_s/ns` | *"Time when the **first sample data** for the frame was received."* | `t0` |
| `metadata_s/ns` | *"Time the **metadata block itself** was emitted."* | `tm` |

So `t0` is frame start **as seen at the bridge** — the first pixel data arriving from the sensor,
not the exposure instant. Our span name "photon→memory" is therefore slightly generous: it is
really *first-sample-at-bridge → frame-in-host-memory*, and excludes exposure.

And the crux, from `operators/sub_frame_visualizer/sub_frame_visualizer.hpp`:

> *"sensor frame start from timestamp_s/ns when present (**PTP-aligned**...)"*

**Hololink's own code documents these stamps as PTP-aligned. We measure them running 36.6 ppm slow
against PTP.** That is the whole report in one sentence.

## What is fixed and what drifts — they are different things

Easy to conflate, so stated plainly:

- **`metadata_s − timestamp_s` = 15.848 ms, fixed.** Both stamps come from the FPGA. Their
  difference is the readout time and it never varies. **This is not what drifts.**
- **`t1 − t0` and `t1 − tm` both grow**, at the same rate. Those cross from the FPGA's stamps to
  the host's arrival stamp.

So the two FPGA stamps are perfectly consistent *with each other* and both increasingly wrong
*relative to the host clock*. They move together.

That is precisely why the fixed 15.848 ms is worth quoting: if only one field were faulty the gap
would change. It doesn't. So this is not a bad field — it is a **single FPGA time source running
slow**, with both stamps read from it.

## What to report, and to whom

Two questions, and the order matters — the second is only worth asking if the first comes back "no
DRAM on the board":

> Does the HSB carrier have external DRAM beside the FPGA? If so, how deep is the frame queue?

Then, and only then:

> The FPGA's PTP servo reports offset-from-master of 1–4 ns continuously (register 0x18C). Over
> the same 32 minutes, the frame timestamps in the metadata (`timestamp_s/ns`, `metadata_s/ns`)
> advance ~35 ppm slower than the PTP-disciplined host clock — 3 seconds per day. `metadata_s −
> timestamp_s` stays constant at 15.848 ms, so the two stamps are consistent with each other and
> inconsistent with PTP. Is the frame-timestamp counter disciplined by the PTP servo, or is it a
> free-running counter that only the servo's own registers track? A soft reset does not re-align
> it; a power cycle does.

## Method note, because this took four attempts

Four conclusions preceded this one — a static buffer, a growing backlog, a plateau (an artefact of
a stale-file bug in my own soak script), and host/FPGA clock drift. Each rested on `t1 − t0` alone,
and `t1 − t0` cannot distinguish them: a growth rate is not a cause. The measurement that worked
put a second, independent signal (the PTP offset) on the same timeline, and it took one afternoon
and about forty lines of code. Sampling the register we already read at startup, continuously,
should have been the first move rather than the fifth.
