---
name: determinism-lab-benchmark
description: Measure and compare with the Determinism Lab - run A/B comparisons across app configurations (kernel, AI resolution, viewers, single-process vs distributed) and across the determinism knobs (RT priority, thread pinning, CUDA green context), and interpret the four latency spans honestly. Use when someone wants to benchmark a machine, compare platforms, quantify what a knob buys, sweep a workload dial, asks "is this number good" or "why did latency get worse", or is preparing results to show a customer. Also use when a measurement looks implausible and you need to work out whether it is real.
---

# Benchmarking with the Determinism Lab

The claim the lab exists to test is narrow and worth stating before measuring anything:

> a latency-critical sensor→compute path holds its deadline, with low jitter, while a heavy AI
> model saturates the same GPU — and the determinism knobs are what make that true.

Everything below is in service of testing that honestly, including the parts that make the
numbers look worse.

## The four measurements

| Span | What it is | Who owns it |
|---|---|---|
| **Photon → memory** (`t0→t1`) | Sensor readout + transport to host memory | The sensor bridge. Largely outside our control |
| **Frame preparation** (`t1→tf`) | CSI unpack, optical-black correction, demosaic | Ingestion. Every camera app pays it |
| **Critical compute** (`tf→t2`) | The application kernel | **The headline.** This is what must hold its deadline |
| **AI workload** (`ai_ns`) | The antagonist, end to end | Soft real-time by design; may miss its deadline |

The split between preparation and critical compute matters more than it looks. Before it
existed, "critical compute" silently included ingestion work, which made the headline number
mean something other than what it said. When comparing against any earlier result, check which
definition it used.

Photon→memory is reported because users care about glass-to-algorithm latency, but treat its
absolute value as the bridge's, not the machine's.

## What you can vary

**Application configuration**

- critical kernel: `off` (bare pipeline) | `roi` (light) | `nbody` (heavy, scales as N²)
- N-body body count — the critical path's difficulty dial
- AI input resolution — the antagonist's intensity dial
- viewers on/off — camera and depth Holoviz windows, real GPU rendering load
- topology: single-process vs distributed (UCXX, separate processes and containers)

**Determinism knobs**

- **K1** SCHED_FIFO priority + core isolation — only meaningful on a PREEMPT_RT kernel;
  degrades to plain pinning elsewhere, so an A/B on a non-RT host measures something else
- **K2** dedicated, core-pinned worker threads per branch
- **K3** CUDA green context — reserves an SM partition per branch so the antagonist physically
  cannot occupy the critical path's SMs

## Method that produces defensible numbers

1. **Change one thing.** Knob A/Bs must hold kernel, body count, AI resolution, viewers,
   topology and engine fixed.
2. **Let it settle.** Discard the first seconds of every run: first-frame CUDA/TensorRT init,
   Holoviz warmup and GPU clock ramp are not steady state.
3. **Short runs for A/B, long runs only for rare spikes.** A minute is plenty to compare p50 and
   spread. Chasing a tail event is a different exercise and needs far longer.
4. **Quote spread, not just p50.** This is a *determinism* lab — p99, max and standard deviation
   are the point. A change that improves p50 and worsens p99 has made things worse.
5. **State n.** p99 over a couple of thousand samples is thin; p99.9 over that is meaningless.
6. **Re-measure the baseline in the same session.** These machines drift with thermal state and
   with whatever else is running.
7. **Confirm the GPU clocks are locked first.** An unlocked GPU changes clock under load and heat,
   so an A/B can be measuring a clock difference rather than your change. Check
   `systemctl is-active determinism-clocks.service` and the actual clocks — see
   `determinism-lab-setup`. Locks are runtime-only and lost on reboot, so a machine that has been
   power-cycled without the boot unit installed is silently back on its governor.

## Pitfalls that have produced wrong conclusions here

**The over-budget regime contaminates everything.** Once total work exceeds the frame period,
the pipeline queues, and *every* span inflates — including ones you did not touch. Frame
preparation going from ~1 ms to ~35 ms is not preparation getting slower, it is queueing. Before
drawing conclusions, check whether the configuration is inside budget at all. If it is not, the
only honest statements are about the over-budget regime itself.

**An engine benchmark is not an in-pipeline number.** The engine build reports the cost of one
inference. The AI span additionally covers the branch's own demosaic, format conversion and
resize, which on an integrated GPU roughly doubles it. Choosing a resolution from the engine
table alone can put a machine over budget while the table said it had headroom.

**A slow number may be a workload sized for another machine.** A body count that is comfortable
on a discrete GPU can be crushing on an integrated one. If a machine looks pathologically slow,
sweep the dial down before concluding the platform is at fault — the knee is usually sharp.

**Comparing across platforms requires the same everything.** Same model (not just "Depth
Anything" — the same variant), same engine shape policy, same scheduler, same kernel and body
count. Two of those have silently differed here and made a whole column meaningless.

**Green-context splits are not a clean single variable.** Requesting different SM counts can also
change how the driver *groups* SMs, so a sweep varies two things at once. Check the driver's
reported partition geometry before attributing a difference to SM count alone.

**Kernels differ in how much they care.** A memory-bound kernel can be almost insensitive to its
SM allocation while a compute-bound one falls off a cliff below some threshold. A knob that
"does nothing" may simply have been tested against the kernel that does not care — which is
also why the knobs are worth building even where they measure flat: they teach which layer
removes which jitter.

**Non-monotonic results with overlapping spreads mean "cannot rank", not "no effect".** Say so
rather than picking the best-looking point.

## Running a comparison

Drive it through the launcher so every run is configured the same way:

```bash
ssh <host> 'SOURCE=<roce|v4l2> HOST_ID=<n> KERNEL=nbody BODIES=<n> AI_SIZE=<n> \
   KNOBS=<""|k1,k2,k3> DISTRIBUTED=<""|1> ENGINE=<path> \
   bash ~/determinism-lab/scripts/run_app.sh start --load'
```

Then read the numbers from the dashboard, or straight from the device's metrics file if you
want to compute your own statistics — the record layout is in `src/common/metrics_wire.hpp`.

Between runs, stop cleanly (`run_app.sh stop`) so the next run gets a fresh file; the dashboard
keys on the newest run and will otherwise show you a blend.

## Reporting

Give the configuration, not just the result. A number without kernel, body count, AI resolution,
knobs, topology, model and platform is not reproducible and will be misread.

Say plainly when a result is inconclusive. A sweep too noisy to rank its points is a real
finding about measurement method; presenting its best point as a recommendation is not.

Prefer a table with p50, p99, max, std and n per configuration, and note the frame budget you are
measuring against so "over budget" is visible rather than inferred.
