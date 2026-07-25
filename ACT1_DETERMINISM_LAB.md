# Act 1 — The Determinism Lab

**HSB determinism-under-load demonstration across IGX Thor Mini, IGX Thor T7000, and DGX Spark**

Document owner: Zhijin Li (NVIDIA Solutions Architect, Healthcare/Physical AI, EMEA)
Audience for the demo: Internal NVIDIA field enablement (SAs / field engineers)
Audience for this document: Claude Code (implementation agent) + the demo builder

---

## 0. Read this first (context you do not otherwise have)

This is one of two demo plans. Act 1 (this document) is a **measurement / comparison** demo run on a lab bench. Act 2 (separate document) is a **closed-loop robot** demo. They share hardware and code but tell different stories. Build Act 1 first — it is lower risk and its instrumentation is reused by Act 2.

You are implementing on real hardware that has documented quirks. Several "obvious" approaches are known to fail. Where this document says "validate early" or "known issue," treat it as a hard gate, not a suggestion. The person you are building for strongly prefers empirical validation over assumed behavior — never report something as working unless you have measured it.

### Hardware inventory (physical devices on hand)

| Device | Role in Act 1 | Networking | OS / kernel |
|---|---|---|---|
| Lattice Holoscan Sensor Bridge (HSB) devkit, CPNX100 board | Sensor source | 2× SFP+ ports, one per camera | FPGA (CrossLink-NX ingress + CertusPro-NX egress) |
| Sony IMX274 stereo camera | The sensor (two independent camera streams) | Each camera → one SFP+ port | — |
| IGX Thor Mini devkit | Comparison node A | MGBE (multi-gig Ethernet), **no ConnectX** | IGX OS with PREEMPT_RT real-time kernel |
| IGX Thor T7000 devkit | Comparison node B (strongest) | ConnectX-7 **and** MGBE | IGX OS with PREEMPT_RT real-time kernel |
| DGX Spark (GB10) | Comparison node C | ConnectX-7 | DGX OS (stock Ubuntu, **non-RT** kernel) |
| USB webcam (generic) | Consumer baseline | USB | on DGX Spark |

### Terminology (do not assume the reader knows these)

- **HSB** = Holoscan Sensor Bridge: hardware that sends raw sensor data over Ethernet straight into GPU memory.
- **HSDK** = Holoscan SDK: the software framework of "operators" (processing nodes) wired into a graph ("pipeline"/"application").
- **Operator** = one processing node in a Holoscan pipeline (receive frame, convert, infer, visualize, etc.).
- **RDMA** = Remote Direct Memory Access: a NIC writing directly into another device's memory, bypassing the CPU.
- **RoCE** = RDMA over Converged Ethernet. In HSDK this is the `RoceReceiverOp`. Requires a ConnectX NIC.
- **CoE / FUSA CoE** = Capture-over-Ethernet. On Thor-class hardware (MGBE) this is the *accelerated* capture path, using the Thor RCE (real-time camera co-processor) + GPUDirect. Implemented by `FusaCoeCaptureOp` / `SIPLCaptureOp`. **This is the accelerated path on MGBE — Thor does NOT need ConnectX to be accelerated.**
- **LinuxReceiverOp / LinuxCoeReceiver** = the CPU/kernel-sockets (non-accelerated / emulation) path. Used for debug or on platforms without the accelerated path. `LinuxReceiverOp` receives RoCEv2 traffic but WITHOUT RDMA (it is not accelerated).
- **PREEMPT_RT** = the Linux real-time kernel patch (mainline since kernel 6.12). Makes the kernel fully preemptible so a high-priority thread is not blocked by lower-priority kernel work → lower and bounded jitter.
- **Jitter** = variance of a latency measurement. For real-time robotics, bounded worst-case jitter matters more than low average latency.
- **PTP** = Precision Time Protocol: sub-microsecond clock synchronization across devices. HSB timestamps each frame at acquisition using PTP.
- **SM** = Streaming Multiprocessor: a GPU compute core cluster. Heavy models saturate all SMs.
- **CUDA Green Context** = a CUDA feature (full runtime API since CUDA 13.1) to reserve a partition of SMs for a specific context, so a latency-critical kernel always has cores available and cannot be starved by other GPU work. Wrapped in HSDK by `CudaGreenContext`.
- **GPU-resident graph** = an HSDK execution mode that captures a linear chain of operators into a CUDA Graph kept resident on the GPU, eliminating per-frame CPU launch/coordination overhead. Operators inherit from `GPUResidentOperator`.
- **FrameAlignerOp** = HSDK operator that holds stereo frames until both share a timestamp, then releases them together. Essential for stereo.
- **Depth Anything** = a heavy monocular-depth transformer model, used here purely as an antagonist GPU load.

---

## 1. What we are trying to achieve

**One sentence:** Prove, with live on-screen measurement, that a latency-critical sensor→compute path on NVIDIA's stack stays fast and low-jitter *even while a heavy AI model saturates the same GPU* — and show exactly which platform layers (real-time kernel, Holoscan scheduler tuning, CUDA SM partitioning, GPU-resident execution) each contribute to that determinism.

**Four specific, defensible claims, each with on-screen evidence:**

1. **Transport & platform matter.** The same sensor data + same compute yields materially better latency and, more importantly, tighter jitter on the accelerated + real-time platform than on a consumer/non-RT one.
2. **PTP hardware timestamping is a real, differentiating capability.** We measure absolute sensor-to-compute latency on a shared sub-microsecond clock — impossible with a USB camera.
3. **Determinism is engineered in layers.** Each knob (PREEMPT_RT, scheduler/thread pinning, Green Context, GPU-resident graph) removes a distinct class of jitter. We toggle them live and watch spikes disappear.
4. **The AI load does not steal from the reflex path** when the platform is configured correctly — and it visibly does when it is not.

**Why this is worth building (the gap it fills):** Prior HSB GTC demos (2024 IGX Orin, 2025 Thor "Christmas tree") were *scalability* demos (many cameras through a switch); the first did not even measure latency. No one has packaged a *determinism-under-load* story as a reusable field-enablement asset. Separately, the Isaac OS team has explicitly stated (internal, Nov 2025) that their #1 problem deploying the SO-101 GR00T app is Holoscan application performance — "ensure operators tick at the right frequencies, reconsider scheduling conditions, pick the right scheduler." Act 1 is a direct, teachable demonstration of exactly that discipline.

---

## 2. Why this route (design decisions & rejected alternatives)

**Why "determinism under load" instead of raw latency.** Raw latency alone is unpersuasive to control engineers and is already covered by prior COE latency work. The differentiated, defensible message is bounded worst-case jitter while the GPU is busy — that is what makes a safety reflex trustworthy. The antagonist (Depth Anything) is what makes the point visible.

**Why these specific comparison axes.** Each comparison must isolate ONE variable:
- **Mini (CoE + PREEMPT_RT) vs Spark (RoCE + stock Ubuntu):** isolates the OS scheduler (RT vs non-RT). This is the cleanest "why the real-time kernel matters" story. Note the wrinkle: the two use different transports (CoE vs RoCE), so state explicitly on-screen that you are comparing *platforms as shipped*, not transport in isolation. If you want a pure OS comparison, additionally run both on their non-accelerated socket paths (LinuxReceiver) so transport is equalized.
- **Mini/T7000 (accelerated) vs their own LinuxReceiver path:** isolates transport (accelerated vs CPU-sockets) on the same box, same OS.
- **USB-on-Spark:** the consumer baseline. Cannot be PTP-timestamped, so measured by inter-arrival jitter only (see §6.4). Framing: "this is what people reach for by default, and here is why it is disqualified for real-time robotics."

**Why the three determinism knobs are shown separately, not as one before/after.** For enablement, engineers must be able to re-explain *which* layer does what. Decomposing into individually-toggleable knobs is the entire pedagogical payload.

**CRITICAL framing correction (do not get this wrong).** On Thor-class hardware the accelerated path is **FUSA CoE over MGBE**, NOT RoCE-over-ConnectX. Thor's RCE + FUSA capture does GPUDirect without needing ConnectX. So:
- IGX Thor Mini: accelerated = FUSA CoE (MGBE). No ConnectX at all.
- IGX Thor T7000: can do BOTH FUSA CoE (MGBE) AND RoCE (ConnectX-7).
- DGX Spark: accelerated = RoCE (ConnectX-7). x86-class, stock Ubuntu.
Do not describe the Mini as "unaccelerated." It is accelerated via CoE. The Mini's distinguishing weakness vs the T7000 is the absence of ConnectX/RoCE and (vs itself) the availability of the LinuxReceiver fallback for the comparison.

---

## 3. Known hardware constraints & failure modes (HARD gates — validate before building on them)

These are empirically documented inside NVIDIA. Respect them.

1. **Multi-stream CoE stereo can crash Thor.** Running 2× 4K30 (i.e. stereo at 4K) over the FUSA/CoE path on Thor has a reproducible crash (buffer failure / RCE fault) within 10s–1min; the *same* config on Spark over RoCEv2 is stable. Mitigations: (a) use `FrameAlignerOp` (its absence was implicated in the crashes), (b) prefer **1080p** for stereo over CoE, or the single-network stereo mode (which is capped at 1080p anyway because one 10G link cannot carry two 4K60 streams), (c) validate the stereo-into-one-Thor config in isolation before relying on it. For Act 1, each host receives only ONE camera, so this risk is largely avoided in Act 1 — but note it for Act 2.
2. **CoE/RCE has an aggregate rate ceiling of ~5000–6000 Hz** across channels; above that, RCE faults. Not relevant to Act 1 (we run at camera frame rate), but do not design any high-rate polling around CoE.
3. **MGBE latency has been observed as "odd"** vs a discrete NIC on the same network. This is fine — it is part of what you are measuring — but do not be surprised by it, and capture it honestly.
4. **FUSA CoE setup is fragile.** `error = 5` = timeout, usually a setup/config issue (sensor not streaming, wrong MAC/IP/interface, RCE firmware vs kernel-module mismatch after SDKM reflash). If reflashing via SDKM, the RCE firmware image and kernel `.ko` modules can desync — a documented failure mode. Keep them matched.
5. **Argus does not run on JetPack 7.x** — do not use any Argus-based camera path on Thor.
6. **PTP quality on MGBE must be verified**, not assumed — it is the dependency for absolute-latency measurement (§6.3).
7. **The one genuine software spike:** wiring a *specific* operator to a *specific* CUDA Green Context while pinning its scheduler thread to isolated CPU cores. The APIs all exist (`CudaGreenContext`, `make_thread_pool`, EventBasedScheduler/MultiThreadScheduler) but confirm they compose as intended before building the whole visualization on top. There is prior art: HSDK ships a benchmark for `SCHED_DEADLINE` scheduling of operators under background load — study it first.

---

## 4. Prerequisites & environment

### 4.1 Software versions (pin these; mismatches cause the failures in §3)
- Holoscan SDK: **v4.2.0 or newer** (GPU-resident graphs and `CudaGreenContext` require recent HSDK; verify the installed version exposes `holoscan::CudaGreenContext` and `GPUResidentOperator`). If the installed HSDK lacks Green Context APIs, upgrade before proceeding.
- CUDA: **13.1 or newer** (Green Contexts full runtime API landed in 13.1).
- HSB / hololink stack: **2.6.0 GA or newer** (Thor IGX platform support arrived in 2.6 with IGX SW 2.1). Confirm the exact HSB release supports the IGX Thor Mini and T7000 (Thor IGX platforms were codenamed Defiant/Stargazer internally).
- JetPack on the Thor boxes: **7.1** (7.2 had a display-resolution regression on at least one unit; 7.1 is the safe baseline). Confirm before flashing.
- IGX OS on Thor boxes must have the **PREEMPT_RT** kernel available and selectable.

### 4.2 Repos to obtain (all reachable per network allowlist: `github.com`, `*.nvidia.com`)
- Public HSB examples: `github.com/nvidia-holoscan/holoscan-sensor-bridge` — this has the IMX274 examples (`imx274_player.py`, latency example, stereo variants) that are your starting scaffold. Study `linux_*_player.py`, `sipl_player`, `fusa_coe_*_player.py`, and the latency test (`tests/test_fusa_coe_vb1940_latency.py`) patterns.
- Holoscan SDK: `github.com/nvidia-holoscan/holoscan-sdk` — study `examples/execution_control/` (async operator execution control) and the schedulers/CUDA-stream/GPU-resident docs; and the `SCHED_DEADLINE` benchmark referenced in release notes.
- HSDK docs to read (via `docs.nvidia.com/holoscan`): "CUDA Stream Handling in Holoscan Applications" (has the "Configuring a CUDA Green Context for an operator" section), "Schedulers," "Resources" (thread pools / `make_thread_pool`), and the GPU-resident graph user guide.

### 4.3 People who have built adjacent pieces (coordinate, do not rebuild)
- **Ian Stewart** — built the GPIO/MCU-trigger latency measurement primitive (~250µs bare, ~1250µs with FUSA pipeline). Nearest prior art to the measurement harness; ask for the code.
- **Jay Carlson** — HSB latency methodology owner.
- **Anisha Goel** — "new synchronized test methodology" for HSB latency.
- **Mahdi Azizian's team** — did the MGBE-vs-i350 latency comparison (microsecond-scale, on Thor).
- **Markus Hrywniak** — has an NVTX injection-timer prototype for low-overhead range statistics (min/max/avg) — directly useful for the jitter histograms without nsys overhead (nsys adds ~12% throughput hit; too heavy for live measurement).

---

## 5. Physical setup

```
                    Lattice HSB board (IMX274 stereo)
                    ┌──────────────────────────────┐
                    │ camera 0 (left)   camera 1(right)│
                    │      │                  │        │
                    │  SFP+ port 0        SFP+ port 1  │
                    │  IP 192.168.0.2     IP 192.168.0.3│
                    └──────┬───────────────────┬───────┘
                           │                   │
        Config 1 (transport, same OS):
             SFP+0 ──► IGX Thor Mini (MGBE, FUSA CoE)   [PREEMPT_RT]
             SFP+1 ──► IGX Thor T7000 (ConnectX-7, RoCE) [PREEMPT_RT]

        Config 2 (OS comparison):
             SFP+0 ──► IGX Thor Mini (MGBE, FUSA CoE)   [PREEMPT_RT]
             SFP+1 ──► DGX Spark   (ConnectX-7, RoCE)   [stock Ubuntu, non-RT]
             USB webcam ──► DGX Spark (consumer baseline, inter-arrival jitter only)
```

Notes:
- The two cameras are independent streams on independent IPs (192.168.0.2 / .3) and can be routed to different hosts. This is the documented HSB behavior and the basis of the whole split.
- There are only two SFP+ ports, so you physically cannot wire all three devkits to HSB at once. Run the two configs as separate bench setups. Reconfiguring between them is itself a talking point about HSB flexibility.
- All hosts that will be compared on absolute latency must discipline to the **same PTP clock** (HSB is the timestamp source). Verify PTP lock on each host before trusting absolute numbers.

---

## 6. Implementation guide

Build in the order below. Each stage has an explicit "done when" gate.

### 6.1 Stage A — Single-camera bring-up on each host (retire setup risk)
Goal: prove each host can receive one IMX274 camera and display it live.

1. On the **T7000**, run the stock IMX274 player over the **RoCE** path (ConnectX-7). Start from `imx274_player.py` and ensure it uses `RoceReceiverOp`. Confirm live video.
2. On the **T7000**, also bring up the **FUSA CoE** path over MGBE (adapt a `fusa_coe_*_player.py` example to IMX274). Confirm live video. (T7000 supports both; you need both later.)
3. On the **Mini**, run the **FUSA CoE** path over MGBE. Confirm live video. If you hit `error = 5`, work through §3 item 4 (check MAC/IP/interface, sensor streaming, RCE fw vs .ko match).
4. On the **Mini** and **T7000**, also confirm the **LinuxReceiverOp** (non-accelerated) path works — you need it for the transport comparison.
5. On the **Spark**, run the **RoCE** path (ConnectX-7). Confirm live video.
6. On the **Spark**, bring up the **USB webcam** via a standard V4L2/OpenCV capture into a Holoscan source operator (NOT Argus — Argus is dead on JP7.x, and anyway this is x86). Confirm live video.

**Done when:** every host shows live video from its assigned source, and you have recorded which receiver operator each is using.

### 6.2 Stage B — Two-branch pipeline (victim + antagonist) on ONE host first
Build and validate the core pipeline on the **T7000** first (most capable, both transports available), then replicate to Mini and Spark.

The pipeline has two branches fed from the same camera source:

```
                    ┌─► Branch A (VICTIM, latency-critical):
                    │      Receiver ─► CsiToBayerOp ─► [trivial cheap op] ─► InstrumentationOp
  Camera source ────┤
                    └─► Branch B (ANTAGONIST, GPU hog):
                           Receiver ─► CsiToBayerOp ─► DepthAnythingInferenceOp ─► sink
```

- **Branch A "trivial cheap op":** compute the mean brightness of a small region of interest, or a tiny fixed-size reduction. It must be cheap enough that its own compute time is negligible — you are measuring the *path*, not the op. This stands in for the reflex path used in Act 2.
- **Branch B Depth Anything:** run it as a TensorRT engine if possible for realism; it must genuinely saturate the GPU. It runs as fast as it can. Its output goes to a sink (or optional small viz) — its result is not the point, its GPU pressure is.
- Both branches share the SAME GPU. That contention is the entire experiment.

Implementation notes:
- Reuse the frame source; do not open the camera twice. Fan out the received frame to both branches (Holoscan supports multiple downstream connections from one output port; a `DoubleBufferTransmitter` is used by default, `AsyncBuffer` is available for lock-free flow).
- Keep tensors on-GPU between operators (Holoscan `holoscan::Tensor` wraps a DLPack capsule → zero-copy handoff; do not round-trip to host).

**Done when:** Branch A produces a per-frame latency number every frame, and starting/stopping Branch B is controllable at runtime (see §6.5 for the live toggle).

### 6.3 Stage C — The measurement scheme (the core enablement payload)
For each Branch A frame, capture:
- **t0** = acquisition timestamp from HSB frame metadata (PTP-stamped at the sensor).
- **t1** = time the frame's last packet is resident in GPU memory on the host (host captures at frame-complete).
- **t2** = time Branch A's cheap op result is ready.
- **Transport latency = t1 − t0.** **Compute-path latency = t2 − t1.** **End-to-end = t2 − t0.**
- Log per-frame; maintain a rolling window (e.g. last 2000 frames) and compute min / max / mean / p50 / p99 / **standard deviation (jitter)**.

Timestamp mechanics:
- HSB stamps acquisition via PTP; read it from frame metadata (see how the HSB examples expose acquisition time; `add_acqtime` operator exists in the Isaac OS operator set as a reference).
- All compared hosts must be PTP-synced to the HSB clock. **Verify PTP lock first** (check `ptp4l`/phc status; confirm offset is sub-microsecond and stable). If MGBE PTP is noisy on the Mini, you can still report per-host *relative* latency and jitter, but flag that absolute cross-host comparison is limited — do not silently present unreliable absolute numbers.
- Use a **low-overhead** timing mechanism for the statistics. Do NOT use `nsys` for the live measurement (it adds ~12% throughput hit). Prefer NVTX ranges with an injection-timer that aggregates min/max/avg (ask Markus Hrywniak for the prototype), or a simple in-process ring buffer of timestamps.

**Done when:** a live-updating latency histogram + rolling stats for Branch A render on screen, updating in real time, on the T7000.

### 6.4 Stage D — The USB baseline (Spark only)
The USB camera cannot be PTP-timestamped, so absolute latency is not measurable the same way. Two honest options:
- **Primary (use this): inter-arrival jitter.** Timestamp each USB frame as it arrives in the app; plot the variance of inter-arrival intervals. This directly shows the consumer path is non-deterministic (variable USB polling, no hardware timestamp, CPU-driven). Message: "you cannot even *measure* true latency here — there is no hardware timestamp — and look how variable arrival is."
- **Optional (only if challenged on absolute numbers): external timer / glass-to-glass.** Point the camera at a high-precision on-screen millisecond timer (or a clock-driven blinking LED) and capture the reaction with a 120fps+ slow-mo, frame-by-frame. This is the classic method used for HSB glass-to-glass measurement. More work; keep in reserve.

**Done when:** the USB path shows a clearly wider inter-arrival distribution than the HSB paths, on the same axis where possible.

### 6.5 Stage E — The three determinism knobs (each independently toggleable at runtime)
This is the heart of the demo. Implement each knob so it can be turned on/off live, and instrument the effect on Branch A's latency trace.

**Knob 1 — PREEMPT_RT kernel + CPU core isolation** (Thor boxes only; Spark stays non-RT to be the counter-example).
- Boot the RT kernel. Isolate a set of CPU cores (`isolcpus=` / `nohz_full=` kernel cmdline, or `cset`/`taskset`) for the latency-critical thread.
- Pin Branch A's receiver + cheap op + instrumentation to isolated cores at high scheduling priority (`SCHED_FIFO`/`SCHED_DEADLINE`).
- "Off" state for demonstration: run the same pipeline on non-isolated cores at default priority (or on the Spark, which has no RT kernel at all).
- Expected effect: removes CPU-scheduling-induced latency spikes.

**Knob 2 — Holoscan scheduler tuning + thread pinning.**
- Use the **EventBasedScheduler** or **MultiThreadScheduler** (NOT the default GreedyScheduler, which is single-threaded and cannot pin operators to specific threads). Set the scheduler explicitly via `Fragment.scheduler` (Python) — recent HSDK always respects an explicitly set scheduler unless overridden by env vars like `HOLOSCAN_STOP_ON_DEADLOCK` etc.
- Create a thread pool with `make_thread_pool` and pin Branch A's operators to dedicated worker threads; keep Branch B's Depth Anything on separate workers so it cannot occupy Branch A's threads.
- Consider setting appropriate scheduling conditions so operators tick at the intended cadence.
- "Off" state: single greedy scheduler, or shared thread pool where both branches contend.
- Expected effect: removes contention where Branch B's operator delays Branch A's operator at the CPU-scheduling / dispatch level.

**Knob 3 — CUDA Green Context (SM partitioning).**
- Use `holoscan::CudaGreenContext` (the "Configuring a CUDA Green Context for an operator" doc section) to reserve a partition of SMs exclusively for Branch A's GPU work, so Depth Anything (Branch B) physically cannot occupy those SMs.
- Note the doc caveat: even with separate green contexts, concurrent execution of independent GPU work is not *guaranteed* — but SM reservation provides stricter isolation than plain separate streams or MPS. Measure the actual effect; report honestly.
- "Off" state: both branches share the full GPU / default context; Branch B starves Branch A's SMs.
- Expected effect: removes GPU-compute-contention spikes (the biggest ones when a transformer is hammering the GPU).

**Knob 4 (bonus) — GPU-resident graph.**
- Make Branch A a linear chain of `GPUResidentOperator`s captured into a CUDA Graph, kept resident to eliminate per-frame CPU launch/coordination overhead. NOTE: all operators in a fragment must be GPU-resident for the fragment to use this mode, and currently only linear chains are supported — Branch A qualifies (it is linear); Branch B / the full app may not, so scope this to Branch A's fragment.
- "Off" state: normal per-frame operator execution.
- Expected effect: flattens residual launch/coordination jitter after the other knobs.

**The scripted live sequence (what the operator does in front of the audience):**
1. Branch A alone → flat, tight baseline. Establish the floor.
2. Start Branch B (Depth Anything), all knobs OFF → Branch A latency erupts into spikes. **This is the problem.**
3. Enable Knob 1 (RT + core isolation) → CPU-scheduling spikes shrink.
4. Enable Knob 2 (scheduler + thread pinning) → dispatch-contention spikes shrink.
5. Enable Knob 3 (Green Context) → GPU-contention spikes collapse.
6. Enable Knob 4 (GPU-resident) → residual jitter flattens.
7. All knobs ON, Branch B still hammering → Branch A back to a flat line, immune to the AI load. **This is the value proposition, in one image.**

**Done when:** each knob can be toggled live and its effect on the Branch A trace is visible and repeatable on the T7000.

### 6.6 Stage F — Replicate across hosts & build the comparison view
- Replicate the Stage B–E pipeline to the **Mini** (CoE path, RT kernel available) and **Spark** (RoCE path, non-RT — knobs 1 is unavailable by design; knobs 2/3/4 may still be shown, which makes the point that hardware is necessary but not sufficient without the RT OS).
- Build the multi-pane comparison view (see §7). Panes: USB-on-Spark (baseline), HSB-on-Spark (RoCE, non-RT), HSB-on-Mini (CoE, RT), HSB-on-T7000 (CoE or RoCE, RT + all knobs).
- Run the same scripted sequence and capture the difference: the tuned T7000 stays flat under load; the Spark stays spiky.

**Done when:** all panes render live, the scripted sequence runs end-to-end, and you have captured a clean "flat vs spiky under load" comparison with numbers.

---

## 7. Visualization / UI requirements

- A live rolling line chart of Branch A per-frame latency (the primary artifact). X = frame index / time, Y = latency (µs). Overlay a moving p99 and a moving std-dev band.
- A live histogram of the latency distribution (this is where jitter is visually obvious — width of the distribution).
- A big, obvious control to **start/stop the Depth Anything antagonist**, and toggles for each of the four knobs, with the current state clearly labelled.
- For the comparison view: side-by-side panes per host, same Y-axis scale, so the audience can compare distribution *width* at a glance.
- Numeric readout: min / mean / p50 / p99 / max / std-dev, updating live.
- If rendering with Holoviz (the HSDK visualizer), you can overlay stats on the video; for the charts, a lightweight companion UI (e.g. a small web dashboard reading the metrics stream, or a matplotlib/plotly live plot) is fine. Keep the measurement path and the rendering path separate so rendering never perturbs the measurement (render on a different thread/core than the isolated Branch A cores).

---

## 8. Talking points to bake into the demo (for the enablement audience)
Each maps to an on-screen moment:
- "Determinism, not just speed — for a safety reflex, bounded worst-case is what matters." (the histogram width)
- "We measure absolute latency on a shared sub-microsecond clock, per frame — you cannot do this with a USB camera." (PTP)
- "Each layer of the stack removes a distinct class of jitter." (the four knobs, one at a time)
- "The AI model running next door does not get to steal from the reflex path — when the platform is configured right." (all-knobs-on under load)
- "This is the exact tuning discipline that turns a Holoscan app from 'not impressive' to production-grade." (ties to Isaac OS team's stated need)

---

## 9. Risks & mitigations (summary table)

| Risk | Likelihood | Mitigation |
|---|---|---|
| Green Context + scheduler pinning don't compose as hoped | Medium | Prototype this ONE thing first (§3.7); study the SCHED_DEADLINE benchmark; fall back to Green Context alone if pinning is troublesome |
| PTP noisy on MGBE (Mini) | Medium | Verify lock first; if bad, report relative jitter per host and disclose the absolute-comparison limitation |
| Depth Anything doesn't saturate GPU enough to show contention | Low | Increase resolution/batch, or run multiple instances, until Branch A visibly degrades with knobs off |
| FUSA CoE setup fails (error=5) | Medium | Follow §3.4; keep RCE fw and .ko matched; verify sensor streaming and MAC/IP/interface |
| nsys/profiling overhead perturbs measurement | Medium | Use NVTX injection-timer (Markus Hrywniak's prototype), not nsys, for live stats |

---

## 10. Definition of done for Act 1
1. All four claims (§1) are demonstrable live.
2. The four-knob scripted sequence runs on the T7000 and visibly removes jitter class-by-class.
3. The multi-host comparison view shows tuned-T7000 flat vs Spark spiky under identical Depth Anything load.
4. USB baseline shows visibly worse inter-arrival jitter.
5. Captured numbers (min/mean/p99/max/std-dev per configuration) are saved for the enablement deck.
6. A short written "how to reproduce" is left in the repo (versions pinned, per §4.1).
