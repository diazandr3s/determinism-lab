# The Determinism Lab

A field-enablement demo that proves, with live measurement rather than assertion, that a
latency-critical sensor→compute path holds its deadline while a heavy AI model saturates the same
GPU — and decomposes *why* into individually switchable determinism knobs.

The narrow claim the lab exists to test:

> A latency-critical sensor→compute path holds its deadline, with low jitter, while a heavy AI
> model saturates the same GPU — and the determinism knobs are what make that true.

Everything here is in service of testing that honestly, **including the parts that make the
numbers look worse.** The lab is built so that the over-budget regime, the knob that measures
flat, and the platform that lacks a real-time kernel are all reachable and visible, because a demo
that can only succeed teaches nothing.

`docs/findings/README.md` indexes what was measured and how each conclusion was reached — including the
several that turned out to be wrong.

---

> ## ⚠️ Set this up on a SEPARATE machine from the one you are benchmarking
>
> Install this repo and run the dashboard on **your laptop, or any spare PC** — then reach the
> device you want to measure over SSH.
>
> **Do not clone it onto the machine under test and work there.** The whole point of the lab is
> the shape of a latency distribution's tail, and that tail is exactly what an editor, a compile,
> an agent session or a browser will perturb. Cores are not isolated on a stock devkit, so work
> done on the measured host lands in the measurement — you end up benchmarking your own tooling
> and drawing conclusions from it.
>
> The builds still *run* on the device (binaries and TensorRT engines are architecture-specific).
> You just *drive* them from somewhere else.
>
> A second, quieter reason: the source tree on your laptop is the source of truth, and deployment
> is a one-way `rsync --checksum`. Edit on the device and the next sync silently reverts it — no
> conflict, no warning, just a confusing hour wondering why a fix did not take.
>
> This is not a slogan. [`docs/findings/dashboard_footprint_on_measured_hosts.md`](docs/findings/dashboard_footprint_on_measured_hosts.md)
> measures what the dashboard's own SSH connections cost the machine they are watching.

---

## Getting started with agents

The lab is built to be driven by an agent. Each step below has a prompt you can paste; the
matching skill in [`.claude/skills/`](.claude/skills/) carries the actual procedure, the traps and
the verification.

You need a laptop with **Python 3.9+** and **passwordless SSH** to each device you want to measure
(`ssh-copy-id <user>@<device-ip>`). Nothing else — no pip, no virtualenv, no node.

### Step 1 — Set up the repo and dashboard, on your laptop

> **"Set up the determinism-lab repo on my laptop and get the dashboard running."**

Runs `determinism-lab-start-here`. Always first: the dashboard holds the **device registry**, so
until it exists there is nowhere to put a machine. It needs no devices to start — open it and the
Home page tells you nothing is registered yet, and what to do about it.

### Step 2 — Register the device you want to measure

> **"Add my IGX Thor T7000 at 10.0.0.7 to the lab and call it 'Bench 1'."**
>
> …or, if you do not know what the box is:
>
> **"Register the device at 10.0.0.7 and work out what it is."**

By hand instead: **⚙ Settings → Add New Host Device**. An IP, a name, and a device family — or
**Other**, and the dashboard asks the machine over SSH what it is.

The device now has a tab, and its page reads *"New host device. Please set up using agents."*
Nothing has been built on it, so there is nothing yet to drive.

### Step 3 — Bring the device up

> **"Onboard the device at 10.0.0.7: check what it can do and build its container image."**

Runs `determinism-lab-onboard`. Discovers GPUs, RDMA/CoE capability, sensor bridge, USB camera and
display, then builds the container image with the right capabilities compiled in. The long, mostly
unattended part.

It also checks **software prerequisites and reports them without installing anything** — driver
version, whether `nvidia-container-toolkit` is registered as a Docker runtime, free disk. A driver
upgrade can need a reboot and on a devkit can mean re-flashing; that is your decision, not an
agent's.

### Step 4 — Build the apps on it

> **"Build the determinism-lab apps on 10.0.0.7 and verify the right receivers got linked in."**

Runs `determinism-lab-setup`. Syncs the source, configures cmake against what that machine actually
has, builds, then checks the binary rather than trusting the build log.

### Step 5 — Build the AI-workload engines

> **"Build the Depth Anything engines for 10.0.0.7."**

Runs `determinism-lab-build-engines`. TensorRT engines are **architecture-specific** — one built
for another machine will not load, so this cannot be skipped or copied across.

### Step 6 — Prove it works

> **"Run the smoke test on 10.0.0.7."**

Runs `determinism-lab-smoke-test`: every (topology × feature) combination launched, each asserted
to produce the measurements it should. The device's page stops saying "please set up" by itself,
the moment real measurements arrive.

### Step 7 — Measure

> **"Compare K1+K2 against no knobs on 10.0.0.7 with the N-body kernel, 2000 samples each."**

Runs `determinism-lab-benchmark`. Or drive it by hand: configure a device on the **Hosts** page and
press **Register Experiment**, do it again with one thing changed, then press **Start All** on the
**Experiments** page — one queue for the whole lab, and a results table that fills in as each point
finishes.

What you can change one-at-a-time includes the ingest path itself: the sensor bridge's transport
(RoCE / UDP sockets / CoE) and digital gain, the synthetic source's transport, resolution and
datagram size, and the webcam's capture mode. Those live in the Source row's ⚙ and are captured per
experiment, so "same machine, different transport" is two rows in one table.

### When something breaks

> **"The T7000 shows offline but the app is running — what is wrong?"**

Runs `determinism-lab-troubleshoot`, which maps symptoms to causes. Deliberately outside the
sequence above: it is what you reach for *when* the sequence broke, so it works from any state.

---

## The four measurements

Every run stamps four timestamps per frame and derives four spans. This split is the core payload —
before it existed, "critical compute" silently included ingestion work, which made the headline
number mean something other than what it said.

| Span | Stamps | What it is | Who owns it |
|---|---|---|---|
| **Photon → memory** | `t0 → t1` | Sensor readout + transport to host memory | The sensor bridge. Largely outside our control, and only measurable where the bridge stamps `t0` |
| **Frame preparation** | `t1 → tf` | CSI unpack, optical-black correction, demosaic | Ingestion. Every camera app pays it |
| **Critical compute** | `tf → t2` | The application kernel | **The headline.** This is what must hold its deadline |
| **AI workload** | `ai_ns` | The antagonist, end to end | Soft real-time *by design*; it is allowed to miss |

At 60 fps the whole host-side path (`t1 → t2`) has **16.67 ms** before the next frame arrives. The
dashboard and the benchmark both report what fraction of frames exceeded it, and how many frames
the pipeline never delivered at all.

Record layout is defined once in `src/common/metrics_wire.hpp` and mirrored in
`dashboard/server/metrics_wire.py`. It carries a version; the aggregator refuses a run written by a
different one, because a silent layout mismatch produces plausible-looking nonsense rather than an
error.

---

## What you can vary

**Workload**

| Dial | Range | Purpose |
|---|---|---|
| Critical kernel | `off` / `roi` / `nbody` | Bare pipeline floor, a GPU-trivial reduction, or an all-pairs N² physics step |
| N-body body count | 16k – 256k | The critical path's difficulty dial. Work is N², so latency roughly quadruples per doubling |
| AI model | DA3-SMALL / DA3-BASE | Depth Anything V3 (Apache-2.0). Both built for every machine's GPU so comparisons stay like-for-like |
| AI input resolution | 98 – 1400, ×14 | The antagonist's intensity dial. One dynamic-shape engine covers the range, so changing it is a restart, not a rebuild |
| Viewers | camera / depth | Real Holoviz windows — genuine graphics load on the measurement GPU |
| Topology | single-process / distributed | One graph, or the antagonist in its own process and CUDA context joined by UCXX |
| Graphics | on / off | Runs or stops the desktop, which renders on the same GPU we measure |

**Determinism knobs** (independently switchable at runtime, `src/knobs/`)

| Knob | What it does | Honest caveat |
|---|---|---|
| **K1** RT Scheduler | SCHED_FIFO priority for critical operators + the EBS dispatcher, PM-QoS C-state inhibit | Needs a PREEMPT_RT kernel. Degrades to nothing elsewhere — an A/B on a stock kernel measures something else |
| **K2** Pin Cores & Threads | A dedicated, core-pinned Holoscan worker pool per branch | Default priority; no RT policy of its own |
| **K3** CUDA Green Context | Reserves an SM partition per branch, so the antagonist physically cannot occupy the critical branch's SMs | The critical kernel is then capped even when the GPU is idle. You trade peak speed for a floor |
| **K4** GPU-resident graph | — | Deferred, not wired |
| CUDA MPS | Lets kernels from different processes run concurrently rather than time-sliced | **Disabled.** Reliably wedges Docker on this bench; plumbing is complete and verified, re-enable is one line once the wedge is understood |

The knobs are built regardless of whether they measure flat on a given workload — that is
deliberate. A knob that does nothing for a memory-bound kernel and everything for a compute-bound
one is precisely the lesson a field team needs.

---

## Platforms

Three machines, chosen so the comparison has a counter-example in it rather than three variations
on a theme.

| | IGX Thor T7000 | IGX Thor Mini | DGX Spark |
|---|---|---|---|
| GPUs | RTX PRO 6000 (dGPU, 188 SMs) + Thor iGPU | Thor iGPU | GB10 (48 SMs) |
| Kernel | IGX OS, PREEMPT_RT | IGX OS, PREEMPT_RT | DGX OS, stock non-RT **by design** |
| Default capture | RoCE (RDMA) | UDP sockets | USB webcam (V4L2) |
| Green context | yes, 4-SM steps | yes, 2-SM steps (20 SMs) | yes, but 16-SM steps only — its realizable set is not uniform |

The Spark is the counter-example: the same hardware story *without* the real-time OS, and without a
sensor bridge. That is what makes the K1 column mean something.

### Capture paths

"Built" = the receiver is linked into the binary, verified with `nm -C` rather than inferred from
cmake's intent. "Runs" = frames measured end to end.

| Platform | RoCE | UDP sockets | CoE (P1772B) | V4L2 webcam | Simulated |
|---|---|---|---|---|---|
| T7000 | **runs (default)** | built | not in image | built | built |
| Mini | no hardware | **runs (default)** | built — *bridge sends nothing* | built | built |
| Spark | built, **not yet cabled** | built | not in image | **runs (default)** | built |

Full detail and the open questions for the sensor-bridge team:
[`docs/findings/capture_paths_and_hsb_findings.md`](docs/findings/capture_paths_and_hsb_findings.md).

### Design choice: one link, one camera

The sensor bridge carries a stereo pair and exposes two SFP+ ports. **This lab deliberately uses
one camera over one link.** The subject is a single latency-critical path, and a second stream
doubles ingest without adding a determinism question that cannot already be asked.

It also keeps 4K available. Measured on the bench: 4K RAW10 @60 is **5.3 Gb/s**, so two streams are
10.6 Gb/s against a 10 Gb/s link — stereo at 4K needs *both* cables, and stereo on one cable forces
1080p. The configuration matrix, the measurements and the stereo recipe (should it ever be wanted)
are in [`docs/findings/hsb_stereo_and_bandwidth.md`](docs/findings/hsb_stereo_and_bandwidth.md).

For flashing the bridge's FPGA, use NVIDIA's own `hsb-flash` skill — this repo has no
FPGA-flashing knowledge and should not invent any. `determinism-lab-onboard` carries the full map
of which NVIDIA HSB skills to reach for and which to avoid inside this repo.

### Simulated frames, for a machine with nothing attached

`--source sim` manufactures the frames, so a bare devkit can run the whole lab — which is the state
most machines are in when someone is evaluating one. Three settings, because they are what decide
what ingest costs:

- **resolution** — the payload is width × height × 4, so this is the size control.
- **transport** — `memory` (fill straight into device memory: the floor), `pcie` (pinned host →
  H2D: the staging copy every non-RDMA front-end pays), `udp` and `tcp` (loopback, so the kernel
  network stack is in the span).
- **chunk size** — bytes per datagram/write on the socket transports. `0` sends the whole frame in
  one write (the floor for a socket path); `1472` is one Ethernet MTU unfragmented. It decides how
  many syscalls a frame costs, which separates per-call overhead from per-byte cost.

Note what `udp` and `tcp` are and are not. They run over **loopback** — one machine, no NIC, no
wire — so they measure the *host-side* protocol cost (syscalls, copies, kernel socket buffers,
softirq scheduling), which is the dominant jitter term on a short link but is not a network
measurement and should never be presented as one.

For the same reason, read `memory` → `pcie` carefully: `memory` fills on the GPU while `pcie` fills
on the CPU, so the gap between them is mostly that CPU fill rather than PCIe. **`pcie` vs `udp` vs
`tcp` is the clean comparison** — all three pay the identical fill.

Every setting is **stored per host** (so a machine comes back the way you left it) *and* **captured
when you register an experiment** — those are different things, and the second is what makes a
sweep a column of rows rather than a setting you keep changing by hand. The launcher reads the
captured value first, the stored one second. The same holds for the sensor bridge's transport and
gain, the webcam's capture mode, and the **source** itself: a point registered as synthetic replays
as synthetic even if that host has since been re-cabled.

It earns its place beyond "no hardware here". **Every stamp comes from one clock**, so on this path
photon→memory is a real elapsed time with no drift term — true of no other front-end, and the
control case for the clock-drift argument that explains why that span reads 330 ms on the sensor
bridge with the bridge behaving perfectly.

It is **never selected automatically**. A machine that quietly measured manufactured frames instead
of its sensor would produce numbers that look entirely real.

It is **not a sensor model**: no lens, no exposure, no rolling shutter, and "readout" is how long a
fill kernel takes, not 15.8 ms of IMX274 scan. It answers *"what does this machine's compute path
do when frames of size X arrive over transport Y"*, and must not be quoted as sensor latency.
Design and reasoning: [`docs/findings/synthetic_source_design.md`](docs/findings/synthetic_source_design.md).

---

## Layout

```
.
├── .claude/skills/     the agent procedures — start-here, onboard, setup,
│                       build-engines, smoke-test, benchmark, troubleshoot
├── src/
│   ├── common/          wire format (metrics_wire.hpp) + platform probes
│   ├── knobs/           K1/K2/K3 implementation + shared scheduler config
│   ├── operators/       roi_reduce, nbody, instrumentation, arrival_stamp,
│   │                    prep_stamp, ai_benchmark, gpu_load, depth_colorize,
│   │                    synthetic_capture
│   ├── capture/         ingest behind one interface — CaptureSource (HSB/RoCE, sockets,
│   │                    CoE, V4L2, synthetic) plus BridgeSession, the sensor bring-up
│   └── apps/
│       ├── critical_path/        single-process build — capture → prepare →
│       │                         kernel → instrumentation, AI + viewers as branches
│       └── critical_path_distributed/  the SAME pipeline across processes — roles:
│                                 critical | ai | camviz | depthviz, joined by UCXX
├── dashboard/
│   ├── server/server.py       the entry point — HTTP, SSE, the page
│   ├── server/collector.py    pulls from every device over SSH, decodes, computes stats
│   ├── server/control.py      acts ON devices: start/stop the app, probe what a box is
│   ├── server/platform_profile.py  who is in the lab (registry) + what each platform IS
│   ├── server/bench.py        registered experiments, fixed-N capture, benchmark driver
│   ├── web/                   the UI — index.html + css/ + js/, no build step
│   └── tests/                 10 suites, stdlib + node only, no device touched
├── scripts/           run_app.sh (launcher), smoke_test.py, span_report.py, engine
│                      builds, GPU clock locking, settle_profile.py, and the one-time
│                      host provisioning: nic_setup.sh, install_ptp_service.sh,
│                      check_versions.sh, inventory.sh
├── docs/findings/     every measurement write-up, including the wrong ones
│                      (see docs/findings/README.md for the reading order)
└── results/           per-run metrics files, benchmark results, host inventories (gitignored)
```

Both apps are built by one cmake project and share the measurement spine — that is what makes their
numbers comparable at all.

**The dashboard runs on your machine, not on a device.** Devices cannot route back over the VPN, so
each device writes a per-run metrics file and the aggregator `ssh … tail -f`s it. All aggregation
and rendering happen locally; the device only appends to a file from a thread already off the
isolated cores. Zero dependencies beyond the Python standard library.

---

## Quick start

The order matters, because each step is what makes the next one possible. The dashboard comes
first: it holds the device registry, so until it is running there is nowhere to put a machine.

### 1. Run the dashboard (on your laptop)

```bash
git clone --recurse-submodules https://github.com/zhijinl/determinism-lab.git
cd determinism-lab/dashboard/server
python3 server.py                 # then open http://localhost:8000
```

**Requirements: Python 3.9+ and nothing else.** No pip install, no virtualenv, no node — the server
is standard library only and the UI has no build step. That is deliberate: a demo you cannot start
because a dependency moved is not a demo.

What it needs from you is **SSH that works without a password** to each device you plan to add:

```bash
ssh-copy-id <user>@<device-ip>     # once per device
ssh <user>@<device-ip> hostname    # must print the hostname with no prompt
```

An alias in `~/.ssh/config` is optional but nicer — the UI accepts either an IP or an alias, and
resolves the alias to its real address for display.

On first run it writes `dashboard/registry.json` (gitignored — it holds addresses). That file, not a
command-line flag, is what decides which machines the dashboard watches. It starts **empty**: the
lab knows nothing about any machine until you register one.

### 2. Add your device — Settings → Add New Host Device

IP, a name, and a device family. Pick the family if you know it; pick **Other** and the dashboard
asks the machine what it is over SSH.

The device now has a tab, but its pane says **"New host device. Please set up using agents."**
Nothing has been built on it yet, so there is nothing to drive.

**Nothing attached to it?** Set **Source** on that device's Hosts tab to *Simulated*. The lab then
manufactures the frames at a size and over a transport you choose, and every other measurement —
the four spans, the kernels, the knobs, the benchmark driver — works unchanged.

### 3. Bring the device up — with agents

This is the long part, and it is what the skills in [`.claude/skills/`](.claude/skills/) are for.
In order:

| | Skill | What it does |
|---|---|---|
| 3a | `determinism-lab-onboard` | Reach it, discover what the platform can do, build the **container image** with the right capabilities |
| 3b | `determinism-lab-setup` | Sync the source, configure cmake, build the **apps**; verify what got linked |
| 3c | `determinism-lab-build-engines` | Build the TensorRT engines **for that GPU architecture** |
| 3d | `determinism-lab-smoke-test` | Prove every combination on that machine produces the measurements it should |

3a and 3b are both "make this machine work" and the split is worth knowing: the **image** is
per-machine and built once; the **apps** are rebuilt whenever the source changes.

The pane stops saying "please set up" on its own, the moment the device produces its first
measurements — nothing to tick off.

### 4. Measure

Everything from here is the UI. **Hosts** is one tab per device — status, device family, controls,
flow diagram, the four charts, a **Register Experiment** row, and a collapsed **Logs** section that
reads the app's own log from the device on demand. **Experiments** holds two tables for the whole
lab: **Registered Experiments** — the queue in run order, with label/repeats/samples editable in
place, a selection column, and **Start All** / **Start Selected** — and **Results** below it, a row
per run and a column per span. Hovering a row in either table highlights its counterparts in the
other.

To drive a device directly instead:

```bash
ssh <host> 'SOURCE=<roce|v4l2|sim> HOST_ID=<n> KERNEL=nbody BODIES=65536 AI_SIZE=714 \
   KNOBS=k1,k2 ENGINE=<path> bash ~/determinism-lab/scripts/run_app.sh start --load'
ssh <host> 'bash ~/determinism-lab/scripts/run_app.sh stop'
```

On a sensor-bridge host the launcher **enumerates the bridge** when you do not name it, so
`HOLOLINK_IP` and `EXPANDER` are optional — it prints what it found. Naming them explicitly still
wins.

**Before trusting any number, lock the GPU clocks.** An unlocked GPU changes clock with load and
temperature, so an A/B can be measuring a clock difference rather than your change. The dashboard
shows the lock state per machine beside its GPU utilisation; `scripts/lock_gpu_clocks.sh` and
`scripts/install_clock_lock_service.sh` apply and persist it. Locks are runtime-only and lost on
reboot, which is exactly why it is on screen.

---

## Benchmarking

The live charts answer *"what is this machine doing right now"*. The **Experiments** page answers
the other question: *"what does this configuration measure, reproducibly, so it can go in a table
next to another one"*.

Register the configuration staged in a device's controls, change one thing, register again — the
queue becomes your matrix. The two halves live on different pages on purpose: you register on the
**Hosts** page, under the controls you just set, and run on the **Experiments** page, which holds
one table for every device so the comparison you queued is the comparison you read. Each point is
launched, given a settle window, and sampled to a fixed target. Results carry their full config,
source, GPU and **the clock-lock state at the time they were taken**, and export to CSV or JSON.

Defaults, with the reasoning that produced them (`dashboard/server/bench.py`):

- **2000 samples per point.** A percentile needs roughly `n ≥ 10/(1−p)` before it stops being
  decided by which particular frames happened to be slow: 1000 for p99, 10000 for p99.9. So p99 is
  the 20th worst sample, not the 2nd — and this is deliberately *not* enough for p99.9, which is
  why nothing here reports one.
- **10 s settle.** Measured, not guessed: the startup transient is confined to ~2 s. An earlier
  estimate of 30 s was wrong by more than 10×. `scripts/settle_profile.py` re-measures it.
- **Every point is a warm restart**, including the first — otherwise point 1 pays a bridge reset and
  PTP re-convergence that no other point pays.
- **Quiet capture.** For the length of a point's capture window that host's live stream comes down
  — the `tail -f`, the 5 s host probe and the run-poller all stand down, and the samples are read
  from the run file afterwards. Whether this measurably improves the numbers is **not
  established**; [`docs/findings/dashboard_footprint_on_measured_hosts.md`](docs/findings/dashboard_footprint_on_measured_hosts.md)
  is candid about a negative result.

Statistics offered across the whole table at once: **p50 / p99 / std / max / abs jitter**. The last
is `max − min`, the full observed spread — a different question from std, which is how wide the
distribution *usually* is. One 40 ms stall in 2000 frames barely moves std and is exactly the event
that breaks a control loop.

Re-running a measured point **adds rows rather than overwriting them**, marked with the attempt
number. The usual reason to re-run is doubt about the very number an overwrite would destroy.

Interpretation rules that have actually prevented wrong conclusions here live in the
`determinism-lab-benchmark` skill. The short version: change one thing, quote spread rather than
p50 alone, state `n`, re-measure the baseline in the same session, and check whether the
configuration is inside budget at all — once it is not, *every* span inflates, including ones you
did not touch.

---

## What has been measured

| Finding | Detail |
|---|---|
| **Graphics is the dominant spike source** | With the desktop running, compute spiked to 70 ms under AI load; stopped, max 3.15 ms and zero spikes over 5 ms. This is why the graphics switch is a first-class control, not a workaround |
| **Green context: the split matters enormously for a heavy kernel, not at all for a light one** | ROI Mean is flat at ~0.5 ms across 16→141 SMs. N-Body needs ~47 of 188 and gains nothing above it. [`docs/findings/green_context_sm_sweep.md`](docs/findings/green_context_sm_sweep.md) |
| **The 16-SM default was a ceiling, not a cliff** | It costs N-Body 2× even at 16k bodies and ~6× from 64k up, and halves the workload the pipeline can carry. There is no body count at which it becomes acceptable. [`docs/findings/nbody_knee_sweep.md`](docs/findings/nbody_knee_sweep.md) |
| **A real determinism trade, at one point** | At 16k bodies, a 16-SM partition is 2× slower at p50 but *tighter* in the tail (p99 2.55 vs 3.05) — the knob converting variance into latency, exactly as advertised |
| **Distributed costs ~nothing** | UCXX hands the frame over by CUDA IPC (same GPU, pointer handover, no host round trip): p50 1.06 ms vs 1.05 ms single-process |
| **An engine benchmark is a floor, not a forecast** | The AI span also covers its branch's own demosaic, conversion and resize — roughly double the engine's own number on an integrated GPU |
| **CoE is blocked on the bridge** | Host stack verified end to end; the MAC receives nothing (`-110 ETIMEDOUT`, `hw_write_idx=0`). [`docs/findings/capture_paths_and_hsb_findings.md`](docs/findings/capture_paths_and_hsb_findings.md) |
| **Photon→memory is the only span that crosses clock domains, and it drifts** | `t0` is stamped by the FPGA, `t1` by the host; the clocks align once at startup then free-run. At 0.36–2.6 ppm measured here that is 30–220 ms/day of latency that does not exist — which produced a convincing "330 ms bridge backlog" that was nothing of the kind. [`docs/findings/clock_drift_not_bridge_backlog.md`](docs/findings/clock_drift_not_bridge_backlog.md) |
| **Two hosts on one bridge share one PTP domain** | BMCA elects a single grandmaster for both, so the *other* host measures its arrival times against a clock it does not control. Five diagnoses were wrong before anyone asked about the topology. [`docs/findings/ptp_two_hosts_one_bridge.md`](docs/findings/ptp_two_hosts_one_bridge.md) |
| **Green context works on the Thor iGPU** | All nine even splits from 2/18 to 18/2 launch and run at 60 fps. GB10's realizable set is *not* a uniform grid — 4, 12, 16, 24 work but 8 fails |
| **The synthetic transports separate cleanly** | 1080p @60 on a dGPU host: `memory` 0.076 ms, `pcie` 2.33 ms, `tcp` 10.5 ms p50. UDP collapses on a stock kernel — `net.core.rmem_max` caps the receive buffer at ~208 KB against a 1013-datagram frame. [`docs/findings/synthetic_udp_capacity.md`](docs/findings/synthetic_udp_capacity.md) |
| **The sensor's digital gain register pairs up** | Brightness is `2^floor(value/2)`: 0 and 1 are both unity, 2 and 3 are ×2. The bring-up default of 4 is therefore **4× the sensor floor**, which is what made a lit scene blow out. [`docs/findings/imx274_gain_and_exposure.md`](docs/findings/imx274_gain_and_exposure.md) |

Representative healthy operating point — T7000 dGPU, N-Body 64k, DA3-BASE @714, clocks locked,
graphics off, n=2000:

```
critical compute   p50 3.10   p99  8.40  ms      AI workload   p50 10.3 ms
frame preparation  p50 1.14   p99  1.93  ms      frames dropped        0
                                                 over 16.67 ms budget  0.0%
```

The critical path is at 19% of its p99 budget while the antagonist occupies 62% of the frame period
on the same GPU, and nothing is dropped. That is the claim, in one line.

**Several documents in `docs/findings/` record conclusions that were wrong**, kept deliberately and marked as
such. The photon→memory investigation alone has five, four of which reached wrong conclusions and
two of which opened by declaring themselves final. That is what the investigation actually looked
like, and it is worth seeing before trusting a confident-sounding header — including the ones in
this file.

---

## Status

| Area | State |
|---|---|
| Measurement spine (4 spans, wire v3) | Done, shared by both apps |
| Single-process app | Done, running on all three machines |
| Distributed (UCXX) app | Done, running on all three machines |
| Knobs K1 / K2 / K3 | Implemented and switchable at runtime |
| Knob K4, CUDA MPS | Deferred / parked (MPS wedges Docker) |
| Dashboard + benchmark driver | Done |
| Capture behind one interface | Done — HSB/RoCE, sockets, CoE, V4L2 and synthetic, chosen at runtime |
| Synthetic source | Done — four transports, configurable resolution and datagram size |
| Smoke test | 15/15 across all machines |
| Dashboard test suites | 10, stdlib + node only |
| GPU clock locking | Applied and persisted on all three |
| CoE capture | Blocked on the sensor bridge |
| Spark RoCE | Built and ready; awaiting a cable |
| Stereo / second camera | **Not supported, by design** — see the design choice above |
| Sim UDP at 1080p and above | Limited by the host's `net.core.rmem_max`; the app now says so in its log |

---

## Pinned versions

| Component | Version |
|---|---|
| hololink (sensor bridge stack) | 2.7.0 (`external/hololink` submodule) |
| Holoscan SDK | ≥ 4.4.0 |
| CUDA | ≥ 13.1 |
| NVIDIA driver | ≥ R560 (CUDA green context requirement) |
| IGX OS (Thor machines) | 2.0, PREEMPT_RT kernel |
| DGX OS (Spark) | stock, non-RT (by design) |

Mismatches do not fail loudly. `scripts/check_versions.sh` gates them.
