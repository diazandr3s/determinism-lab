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
| **Photon → memory** (`t0→t1`) | Sensor readout + transport to host memory | The sensor bridge. Largely outside our control — *except on the synthetic front-end, where it is the dial* |
| **Frame preparation** (`t1→tf`) | CSI unpack, optical-black correction, demosaic | Ingestion. Every camera app pays it |
| **Critical compute** (`tf→t2`) | The application kernel | **The headline.** This is what must hold its deadline |
| **AI workload** (`ai_ns`) | The antagonist, end to end | Soft real-time by design; may miss its deadline |

The split between preparation and critical compute matters more than it looks. Before it
existed, "critical compute" silently included ingestion work, which made the headline number
mean something other than what it said. When comparing against any earlier result, check which
definition it used.

Photon→memory is reported because users care about glass-to-algorithm latency, but treat its
absolute value as the bridge's, not the machine's.

**It is the one span that crosses clock domains, and therefore the one that can be wrong while
everything looks fine.** `t0` is stamped by the FPGA and `t1` by the host; the clocks are aligned
once at startup and then free-run. At 1 ppm that is **86 ms/day** of latency that does not exist,
and this bench measures 0.36–2.6 ppm — enough to have produced a convincing 330 ms "bridge
backlog" that was nothing but drift. It goes both ways: a negative drift can push the span *below*
the sensor readout time, which is impossible and is the clearest tell.

On a two-host bench the usual cause is the OTHER host: both end up in one PTP domain, BMCA elects
one grandmaster, and if that host's clock is undisciplined this host inherits the error. **Run one
bridge host at a time.**

So before quoting it: check the **CLOCK DRIFT** pill, and prefer the **readout** component
(`tm − t0`), stamped entirely by the bridge and unable to drift — 15.85 ms with std 0.00 on the
IMX274 at 4K60. If you need true end-to-end latency, measure it from the pixels rather than the
clocks: `--latency-probe` plus `scripts/probe_latency.py` steps the sensor gain and reports which
frame the change lands in (~30 ms, 1.8 frames, on a healthy rig).
See `docs/findings/ptp_two_hosts_one_bridge.md`.

**Drift corrupts the STANDARD DEVIATION, not just the median** — which matters more, because std
is the determinism metric. A linear ramp of amplitude A across the sample window contributes
roughly `A/sqrt(12)` to the std. At 236 ppm over a 33 s window that is ~2 ms of pure artefact
sitting on top of ~0.1 ms of real jitter. So a drifting clock does not merely shift photon→memory,
it makes its jitter unreadable. The dashboard now says so beside that row's title.

Do **not** detrend it to make the number look better: removing the ramp hides a real fault in the
rig. Fix the clock.

The other three spans are immune: all are differences between two host stamps in a single clock
domain.

## What you can vary

**Application configuration**

- critical kernel: `off` (bare pipeline) | `roi` (light) | `nbody` (heavy, scales as N²)
- N-body body count — the critical path's difficulty dial
- AI input resolution — the antagonist's intensity dial
- viewers on/off — camera and depth Holoviz windows, real GPU rendering load
- topology: single-process vs distributed (UCXX, separate processes and containers)

**Ingest**

Each front-end exposes the choices it actually has, in the Source row's ⚙ on the Hosts page:

| Source | Settings |
|---|---|
| **HSB** | transport — `auto` (fastest this machine can do now) / `roce` / `sockets` / `coe` |
| **Simulated** | transport — `memory` (device memory: the floor) / `pcie` (pinned host → H2D) / `udp` / `tcp` (loopback, so the kernel network stack is in the span); resolution, which sets the payload; and **chunk size**, the bytes per datagram on `udp`/`tcp` |
| **USB** | capture mode — MJPG vs YUYV is a **6× frame-rate difference** at 1080p on the C615 |

Every one of these is **stored per host** (so a machine comes back the way you left it) *and*
**captured when you register an experiment** (so a point replays as recorded). Those are separate
properties and it is worth not merging them: the stored value is the default, the captured value
is what that row ran with — **including `source`**, so a synthetic point stays synthetic even if
the host has since been re-cabled. The launcher reads the captured value first, the stored one
second. True cabling — bridge address, camera port, `/dev/videoN` — is registry-only, because
replaying a run must not dictate what hardware is plugged in.

**Chunk size is a real axis, not a tuning constant.** It decides how many syscalls a frame costs,
which separates per-CALL overhead from per-BYTE cost: `0` sends the whole frame in one write (the
floor for a socket path), `1472` is one Ethernet MTU unfragmented (closest to a real NIC), `8192`
is the default and is neither — on loopback that is still one datagram, so it reproduces a similar
*number* of sends and nothing about fragmentation. The gap between one-piece and a small chunk IS
the cost of packetisation.

`HSB over sockets` is not hypothetical: it is what the Mini does, having no RDMA NIC. Same bridge,
same sensor, same stream, different wire protocol — which is exactly the comparison
`docs/findings/capture_paths_and_hsb_findings.md` is about.

**`coe` is selectable and labelled "never seen a frame on this bench."** The bridge has never
emitted one (`-110 ETIMEDOUT`, `hw_write_idx=0`), which is why `auto` never picks it. Choosing it
is how you retest that after a bridge change, not how you get frames.

Transport is the only axis that moves **photon→memory** by design, and on the synthetic path that
span is uniquely trustworthy in absolute terms: every stamp comes from one clock, so there is no
drift term in it (see below for why that matters everywhere else).

Two rules. The four sim transports on ONE machine are directly comparable — same generator, same
graph, same downstream spine. A sim number and a sensor-bridge number are **not**: there is no
lens, no exposure and no readout on the sim path, so quoting it as sensor latency is wrong even
though the chart is labelled the same way.

**Measured on an RTX PRO 6000 host at 1920×1080 RGBA @60, 2400 samples after settle** — the shape
to expect, and one trap:

| transport | photon→memory p50 / p99 / std (ms) |
|---|---|
| `memory` | 0.076 / 0.134 / 0.015 |
| `pcie` | 2.331 / 4.099 / 0.571 |
| `tcp` | 10.520 / 12.500 / 0.773 |
| `udp` | collapsed — 127 frames of 11232 |

Read `memory` → `pcie` carefully: `memory` fills on the GPU and `pcie` on the CPU, so most of that
gap is the fill, not PCIe. **`pcie` vs `udp` vs `tcp` is the clean comparison** — all three pay the
identical fill.

The UDP collapse is **the host's socket buffer, not the protocol**: `net.core.rmem_max` defaults to
~208 KB and a 1080p frame is 1013 datagrams, so essentially every frame loses a piece and assembly
restarts. The app now says so in its log, naming the sysctl. Until it is raised, compare the four
transports at a payload where all four complete (640×480 does). A row that lost 99% of its frames
is not a slower measurement of the same thing. See `docs/findings/synthetic_udp_capacity.md`.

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
   Holoviz warmup and GPU clock ramp are not steady state. Measured rather than guessed here — the
   transient is confined to the first ~2 s, and the benchmark driver discards 10 s. An earlier
   estimate of 30 s was wrong by more than 10×, in the safe direction but at real cost in bench
   time per point. `scripts/settle_profile.py` re-measures it on a long run.
3. **Short runs for A/B, long runs only for rare spikes.** A minute is plenty to compare p50 and
   spread. Chasing a tail event is a different exercise and needs far longer.
4. **Quote spread, not just p50.** This is a *determinism* lab — p99, max and standard deviation
   are the point. A change that improves p50 and worsens p99 has made things worse.
5. **State n, and do not quote a percentile it cannot support.** A percentile needs roughly
   n ≥ 10/(1−p) before it stops being decided by which particular frames happened to be slow:
   1000 for p99, 10000 for p99.9. The default 2000 samples is twice what p99 needs and nowhere
   near p99.9, which is why nothing in the lab reports one. `max` is a single observation, not an
   estimate of anything — quote it as the worst frame seen, not as a bound.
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

Use the dashboard's **Benchmark** section rather than driving runs by hand. It exists because
every rule above is easy to state and easy to violate by accident, and the driver enforces the
mechanical ones for you: a fixed sample count per point, a settle window discarded from every run,
a warm restart for every point including the first, and a capture bound to one run id so two runs
can never blend into one row.

Registering happens **on the Hosts page**, in one row under the controls you just set: dial in a
configuration, click **Register Experiment**, change one thing, register again — the queue is your
matrix. That row shows only a count and an optional label; repeats and samples take their defaults
(1, and 2000 samples after a 10 s settle, ~40 s per point) and are editable later on the
Experiments page, which is where you are when you actually want to change them.

The Experiments page holds the queue and the results as two tables, in registration order, linked:
hovering a row in either lights its counterparts in the other.

**Registered Experiments** is the whole lab's queue in the order the driver will take it. Label,
repeats and samples are editable in place until a point has been measured, after which it is
frozen — a result is a record, and renaming it would leave the two tables disagreeing. Labels
default to `<device>-<n>`; the Configuration column is the full description, knobs spelled out.

Two run buttons in that header:

- **Start All** — every point on every device, one machine at a time. Each device is stopped when
  the run finishes.
- **Start Selected** — only the points ticked in the first column (its header is a *Select All*
  button). This is also **how you re-measure**: tick a point that has already run and press it.

**Re-running never overwrites.** It captures every repeat again and adds rows alongside the old
ones, marked `·2`, `·3` for the attempt. That is deliberate — the usual reason to re-run is doubt
about the very number an overwrite would destroy, and the spread between two identical runs is
itself a measurement in a lab whose subject is jitter. Use *Clear results* if you want a clean
table.

**Results** exists from the moment something is registered, one row per outstanding repeat reading
`n/a`, turning yellow `capturing…` as the driver reaches it. The statistic selector — **p50 / p99 /
std / max / abs jitter** — applies to the whole table at once, deliberately: reading p50 on one row
against p99 on another is the mistake the page exists to prevent.

**abs jitter is max − min**, the full observed spread, and it answers a different question from
std. std is how wide the distribution usually is; abs jitter is how bad it ever got, which is what
a control loop has to budget for. One 40 ms stall in 2000 frames barely moves std and is exactly
the event that breaks a real system.

### Reading one run outside the driver

`scripts/span_report.py <run.bin>` prints all four spans of a single finished run — n, p50, p99,
max, std, plus dropped frames and achieved fps — discarding the same 10 s settle the driver uses.
It is the right tool when you have launched something by hand and want to know what it cost,
rather than re-deriving it from the raw records each time. `--skip-seconds` and `--label` adjust
the window and the heading.

Each row carries its full configuration, source, GPU and **the clock-lock state at the time it was
taken**, and is flagged `ABORTED`, `SHORT` or `UNLOCKED` when it is not comparable with its
neighbours. Hover a label for the config it ran with, and the `done` pill for sample count, dropped
frames, share over budget and when it was measured. Export to CSV or JSON from the table. Results
are also written to `results/benchmarks/` beside the aggregator as they are collected.

What the driver does *not* decide for you is still yours: whether the comparison is one variable,
whether the configuration is inside budget, whether n supports the percentile you are about to
quote, and whether the baseline was re-measured in this session.

By hand, when you want something the driver does not cover — a dial sweep, or a run longer than a
capture:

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
