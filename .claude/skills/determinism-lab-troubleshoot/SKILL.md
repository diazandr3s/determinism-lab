---
name: determinism-lab-troubleshoot
description: Diagnose Determinism Lab failures from their symptoms - an app that will not start or "keeps restarting", a chart that is empty or lagging, frames that never arrive, a distributed role that dies, a viewer that looks wrong, or a measurement that is implausible. Use whenever something in the lab misbehaves on any device, when an error string like "failed to create out_message", "No sendable buffer found", "std::invalid_argument: stoi", "Deadlock detected", "CoE capture failed", or "engine plan file is generated on an incompatible device" appears, or when a change works on one machine and fails on another. Prefer this over guessing at causes.
---

# Diagnosing Determinism Lab failures

Start from the symptom, not from what you last changed — in this system the two are usually
unrelated, and several bugs here were masked by others until the first was fixed.

## First, get the evidence

Almost everything is a systemd unit running a container, so the journal has the real error. The
dashboard will only ever tell you *that* something failed.

```bash
# single-process app
ssh <host> 'systemctl is-active critical-path; sudo journalctl -u critical-path --since "-5 min" --no-pager -o cat | tail -30'

# distributed roles
ssh <host> 'for u in ucxx-critical ucxx-ai ucxx-cam ucxx-depth; do
    printf "%-14s %s\n" $u "$(systemctl is-active $u)"; done'
ssh <host> 'sudo journalctl -u ucxx-critical --since "-5 min" --no-pager -o cat | tail -30'
```

Is data reaching disk? This separates "the app is broken" from "the dashboard is broken":

```bash
ssh <host> 'F=$(ls -t ~/determinism-lab/results/run_*.bin | head -1); \
  a=$(stat -c%s $F); sleep 5; b=$(stat -c%s $F); \
  echo "$(( (b-a)/64 )) records in 5s"'
```

## Symptom → cause

### The app will not start

| Symptom | Cause | Fix |
|---|---|---|
| `terminate called ... std::invalid_argument: stoi` at startup | An option not in the app's table got prefix-matched to one that is, and swallowed the next argument as its value. glibc only calls a prefix ambiguous when candidates differ in `has_arg`/`flag`/`val` — identical ones resolve silently to the first. Appears only when another flag *follows* the offending one | Declare the flag explicitly; an exact match short-circuits the prefix search |
| `Invalid file path: ....engine` then the whole app exits | AI engine missing, or built for another GPU architecture | Build one for this machine (`determinism-lab-build-engines`). The app should degrade to critical-path-only rather than die — if it dies, that guard is missing |
| `engine plan file is generated on an incompatible device, expecting compute X got Y` | Engine built for a different architecture, often copied between machines | Rebuild on the target; check `CUDA_VISIBLE_DEVICES` during the build on multi-GPU hosts |
| `could not resolve a discrete GPU UUID` | GPU selection excluded every GPU present (e.g. "the one that is not integrated" on an integrated-only host) | Select by what is present, not by exclusion |
| `unsupported device id: GPU-...` from docker | Integrated GPUs resolve through CDI and reject UUID pinning | Pin by UUID only when there is a choice to make; otherwise use all GPUs |
| `docker: create "..." includes invalid characters for a local volume name` | A shell lookup matched its own command line (classic `ps \| grep` self-match) and produced garbage | Read `/proc/<pid>/cmdline` instead of parsing `ps` |
| `unbound variable` under `set -u` | A variable is only assigned inside a loop that did not execute | Initialise before the loop |

### It starts, then dies

| Symptom | Cause | Fix |
|---|---|---|
| `failed to create out_message`, seconds to minutes in | A `BlockMemoryPool` ran dry. Depth must cover the pipeline's **in-flight** depth, which the *slowest consumer* sets — not the operator owning the pool. A slow kernel, an over-budget AI branch or a newly-working viewer all deepen the queue | Raise the block count. Keep pools consistent — one shallow pool among deep ones is exactly what starves |
| `Too many chunks allocated, memory of size N not available` every frame | Same cause, non-fatal variant | Same fix |
| `CudaStreamPool reached capacity(5)` plus huge spikes | Operators fell back to GXF's default stream pool, whose max size is small | Give each branch an explicitly sized stream pool |
| Roles exit right after "Loading extensions from configs" (`exit 139`) | Segfault building the graph — usually a null operator, e.g. a consumer built the sensor-bridge graph on a host without that stack | Ensure consumers are told which front-end is on the wire |
| `Tensor '' not found in message.`, zero frames recorded, on **one front-end only** | A consumer used an operator's default `in_tensor_name` of `""`. The webcam ingest emits a **named** tensor (`"frame"` — its critical kernels need a TensorMap), the sensor bridge emits an unnamed one, so the default matches exactly one of them | Ask the source: `CaptureSource::tee_tensor_name()`. Note the critical kernels survive this because they iterate the map instead of naming a key — so the app "works" while the AI branch is dead |

### It runs but a chart is empty

| Symptom | Cause | Fix |
|---|---|---|
| AI chart empty, everything else fine | No engine on this machine, or the AI branch was disabled at startup | Check the launch log for a disabled-AI message |
| AI chart empty **only when the depth viewer is on** | The operator that closes the AI span was created in the `else` of "is the viewer on", so enabling the viewer removed the measurement from the graph | Create it unconditionally; let the viewer be an *additional* consumer |
| A span missing on one capture path only | The stamp exists in one compose path and not the other | Stamps belong in shared code, not per-path |
| `transport` missing on a sensor-bridge host | No hardware timestamp arriving — a capture or PTP problem, not a dashboard one | Check the receiver started and PTP converged |
| **`--source sim`**: photon→memory sits at almost exactly one frame period and will not move | The generator cannot keep up. It stamps t0 at the SCHEDULED instant, so falling behind shows as growing latency rather than as a lower frame rate — which is the honest signal, and looks like a plateau | Lower `SIM_FPS` or `SIM_BYTES`. `stop` logs the dropped-frame count |
| **`--source sim`** with `udp`: frames arrive but the count is short | Datagrams dropped in the kernel. A frame is many datagrams and the receiver is not always in `recv()` | Expected under load at large payloads — it is the transport being measured. Compare against `tcp` before blaming the app |
| **`--source sim`**: `bind(UDP port …): Address already in use` at start | A previous run's socket, or two sim hosts sharing a port | The port is per host — change `SIM_PORT`, or wait for the old socket to clear |
| Chart advances in 1 Hz bursts while others are smooth | A `tail` fell back to polling because the file did not exist when it started, and stays polling | Bound the poll interval (`-s`), or start the tail after the file exists |
| Charts show a stale run | Stale binary, or an old file being replayed | Rebuild on the device; confirm the newest run file is growing |

### Frames never arrive

| Symptom | Cause | Fix |
|---|---|---|
| Link up, PTP converged, receiver started, **zero frames, no error** | Wrong sensor-bridge expander configuration. Differs per camera and fails completely silently | Check the camera under ⚙ on the host's **Source** row. If the row says **CABLE MOVED**, the address changed and the camera was moved with it — that is almost certainly the cause |
| `photon→memory` grows without bound, or reads hundreds of ms, while the other three spans are fine | The bridge is taking its clock from a **different host**. It has one PTP client bound to one port; whoever is cabled there owns the board's clock and everyone else measures against it. With nothing on that port, `t0` is a counter since reset | Look at the Source row's glyph. **!** means the bridge is not taking its clock from this host — move its cable to the bridge's other port. Full story: `docs/findings/ptp_two_hosts_one_bridge.md` |
| `No sendable buffer found in input message`, once per frame | A UCXX sender resolves its buffer **by name**; the default is the empty string, which only matches an *unnamed* tensor. Any upstream operator configured with an output tensor name breaks it | Set the sender's `tensor_name` to match what upstream produced |
| Consumer connects, builds its context, then `Deadlock detected after dispatch due to external event` | Nothing is arriving. Either the producer is dropping (above), or the graph has no async source and the scheduler gave up | Fix the producer first; check the app configures the event-based scheduler rather than the default greedy one |
| `Message truncated` on receive | Receive buffer sized for a different payload than the sender's | The source must own the payload size; never let the consumer guess |
| CoE: `CoE capture failed (error = 5)`; kernel shows `CoE capture status failed: -110` and `hw_write_idx=0` | `-110` is `ETIMEDOUT`, `hw_write_idx=0` means the MAC received nothing. If the host log also shows `Enabling 1722 COE`, the host did everything right and **the bridge is not emitting CoE** | Host side is done; take it to the sensor-bridge owners. See `docs/findings/capture_paths_and_hsb_findings.md` |
| Sockets receiver drops frames at high resolution | Kernel receive buffer too small | Raise `net.core.rmem_max`, and persist it in `/etc/sysctl.d` or it reverts on reboot |
| `--source sim --sim-transport udp` completes almost no frames, and the log says *"UDP receive buffer is N B, not the M B requested — capped by net.core.rmem_max"* | The same cause, in the synthetic front-end. `setsockopt` **succeeds** while silently clamping, so the operator asks for 16 MB and gets ~208 KB. A 1080p frame is 1013 datagrams; that buffer holds ~25, so every frame loses a piece and assembly restarts | Raise `rmem_max`, or use a larger `--sim-chunk` so a frame is fewer datagrams, or compare transports at a payload where all four complete. Do **not** report this as "UDP is slow" — TCP moves the identical payload at the identical rate with no loss. `docs/findings/synthetic_udp_capacity.md` |
| `journalctl -u critical-path` shows only "Started"/"Main process exited" and none of the app's output | The unit writes `StandardOutput=append:` to a file, which **replaces** journal capture rather than adding to it — deliberately, because reading the journal costs the measured host ~0.06 s of CPU per read and `tail` costs nothing | Read `~/determinism-lab/results/app_host<N>.log` (and `.log.prev` for the run before). The dashboard's **Logs** section on each host tab does exactly this |
| The app prints its `--help` and exits 1 | An argument it does not recognise — almost always a **stale binary** against a current `run_app.sh`. The launcher is deployed by `rsync`; the binary is rebuilt separately, so they drift | Rebuild on that device (`determinism-lab-setup`). The tell is a flag in the launched command line that does not appear in the usage text |
| `Device with 192.168.0.3 not found` on a machine that has no sensor bridge | A `SOURCE` the launcher did not recognise, falling through to the bridge branch. Current builds refuse an unknown source by name; an older copy of `run_app.sh` does not | Sync `scripts/` to that device. This is what a stale launcher looks like when the dashboard sends it a front-end added after it was deployed |
| A synthetic run "finishes" instantly with `frames processed: 0` | The source returned without emitting on every call, and the frame-limit condition counted each no-op — so 3000 "frames" burned in tens of milliseconds | Look for a mismatch between what the sender writes and what the receiver expects (this happened once when the TCP sender began chunking and the receiver still demanded whole frames). The tell is `Total execution time` in the log being implausibly short |
| An experiment measured something other than what its row says | A point registered before `source` was captured per experiment | Re-register it. Current builds capture `source` and every ingest setting, so a row replays as recorded — but a queue entry written by an older build has no `source` in its config and falls back to whatever the host is set to now |

### The image looks wrong

| Symptom | Cause | Fix |
|---|---|---|
| Colours wrong, "almost like the demosaic is broken", worse as more branches are enabled | The image-correction operator works **in place** and re-emits the same entity. Several of them on one fan-out correct the same buffer repeatedly and race. This also corrupts the critical path's own input | Correct once, fan out afterwards. Demosaic consumers are read-only and safe |
| Colours wrong consistently, independent of branches | Hardcoded CFA phase or CSI pixel format that does not match the sensor | Read both from the sensor, never hardcode |
| Image is **blurry / soft** | Four different causes, only one of which is focus | See *Camera focus and exposure* below — rule out the other three first |
| Image is **blown out** once you add light | Almost always the **digital gain**, not the exposure. Bring-up applies `--digital-gain 4` by default — a 4× multiply on the whole frame, inherited from hololink's `imx274_player` example | `DIGITAL_GAIN=1 ./scripts/run_app.sh start` is the one-line test. Then `EXPOSURE` / `ANALOG_GAIN` if it is still wrong |
| `Device with 192.168.0.3 not found` on a host that HAS a bridge | The launcher's default address, not this bench's. The bridge announces its own address; the registry holds it | Enumerate rather than guess, and pass `HOLOLINK_IP=` / `EXPANDER=`. Getting the expander wrong is silent: link up, PTP converged, receiver started, **zero frames** |

| Only one camera of the stereo pair produces frames | **By design.** This lab is single-link, single-camera — one `find_channel`, one `DataChannel`, one sensor, and `expander_configuration` selects which. Stereo additionally needs the bridge's `0x8` enable and a second capture branch, neither of which exists here | Nothing to fix. `docs/findings/hsb_stereo_and_bandwidth.md` explains the choice and what stereo would take. Note two 4K streams are 10.6 Gb/s against a 10 Gb/s link, so single-cable stereo forces 1080p |

### Camera focus and exposure

**There is no software focus.** The IMX274 driver exposes exactly `set_exposure_reg`,
`set_analog_gain_reg`, `set_digital_gain_reg`, `set_mode` and `test_pattern` — no focus, no VCM,
no lens register anywhere in the SDK. The lens is screwed into an M12 holder and its *position on
that thread* is the focus. Nothing stores it and nothing needs to: it is where you left it, across
reboots and power cycles, until something physically moves it.

To adjust: loosen the small set screw on the side of the holder (forcing the barrel against a
locked screw can crack the mount), start the app with `--show-camera` pointed at something
detailed **at the distance you will actually demo at**, turn the barrel a few degrees at a time,
then tighten the screw. Depth of field at 4K on a fast lens is shallow — it will be sharp at one
distance, not everywhere.

**Before touching the lens, rule out three things that look identical to bad focus:**

1. **The pipeline does a minimal demosaic and no ISP.** `BayerDemosaicOp` with
   `interpolation_mode: 0`, no sharpening, no lens-shading correction, no noise reduction — every
   ISP stage would add latency to the thing being measured. The image is *inherently softer* than
   any phone or webcam output even when perfectly focused. This is frequently the whole answer.
2. **Camera mode.** Mode 0 is 4K, mode 1 is 1080p. 1080p upscaled into a large window looks soft
   for reasons unrelated to the lens.
3. **The protective film.** New modules ship with a peel-off film over the lens. Easy to miss, and
   it looks exactly like a focus problem.

**Digital gain values are measured, not guessed** (`docs/findings/imx274_gain_and_exposure.md`):

| `--digital-gain` | brightness |
|---|---|
| 0, 1 | ×1 — the floor |
| 2, 3 | ×2 |
| 4 (the default) | ×4 |

Odd values do nothing: the register pairs up, so every step of **two** doubles it. **1 is already
the minimum** — it cannot go lower, and anything darker has to come from exposure or analog gain.

**Exposure and gain are settable** (`--exposure`, `--analog-gain`, `--digital-gain`; `EXPOSURE`,
`ANALOG_GAIN`, `DIGITAL_GAIN` for the launcher). `-1` or unset leaves the sensor mode's default,
which is the vendor's table and a better starting point than a number you invented. Digital gain
is the exception: it defaults to **4** because bring-up has always applied that, so leaving it
unset would silently change every image this lab has produced. Bring-up prints what it applied:

```
sensor: exposure=mode default analog_gain=mode default digital_gain=1
```

**Digital gain is a dashboard control**: Hosts → the device's tab → Source → ⚙ → Digital gain.
It is staged like the transport, so it is captured when you register an experiment and two points
can differ by gain alone. Save makes it that host's default.

**From an agent or the command line**, the launcher now finds the bridge itself:

```bash
ssh <host> 'cd ~/determinism-lab && HOST_ID=<n> SOURCE=roce DIGITAL_GAIN=0 FRAMES=0 \
    ./scripts/run_app.sh start --show-camera'
```

No `HOLOLINK_IP` or `EXPANDER` needed. When either is unset the script enumerates the bridge — its
own broadcast announcement — and prints what it found:

```
sensor bridge announced: 192.168.0.2 camera 0
```

That costs ~8 s and runs only when the value was not supplied, so the dashboard's restart path
(which always passes both from the registry) is unaffected. It replaced hardcoded defaults of
`192.168.0.3` / expander `1`, which were one bench's cabling written into a script every bench
runs: the wrong address failed loudly, and the wrong expander failed **silently with zero
frames** — link up, PTP converged, receiver started, no error anywhere.

These flags are only passed when set, so a device whose binary predates them is never handed one
it does not know — that failure prints the app's usage and exits 1, which reads nothing like
"your launcher is newer than your build".

### A control is greyed out, or a capability seems missing

| Symptom | Cause | Fix |
|---|---|---|
| A button is disabled on a machine that demonstrably supports the feature | A hardcoded per-host capability table that was accurate when written and is now stale. The comment next to it will confidently explain why the capability is absent | Probe the machine instead. Where the host can answer ("is this binary present", "is there an RDMA device"), ask it rather than tabulating it |
| A machine reports a front-end or GPU it does not have | Same class: a per-host constant rather than something the run reports | Have the run report what it actually used, and derive the UI from that |
| A measurement row is greyed out on a machine that has the hardware for it | Availability derived from a static table rather than from the run | Derive from the source the run reported |

This category has recurred more than any other in this project. The tell is always the same: a
per-host constant that was correct on the day it was written, with a comment explaining why,
and nothing that updates either when the machine changes. If a fact can drift, do not store it
next to a comment -- store the question and ask the machine.

### Numbers look implausible

| Symptom | Cause | Fix |
|---|---|---|
| Every span inflated, including ones you did not touch | Over budget → the pipeline is queueing. Preparation going from ~1 ms to tens of ms is queueing, not preparation | Reduce the workload until inside budget, or state explicitly you are measuring the over-budget regime |
| One machine dramatically slower than a comparable one | A workload dial sized for a different class of GPU | Sweep it down; the knee is usually sharp |
| Two platforms' AI numbers not comparable | Different model variants, or different engine shape policy | Same model everywhere before comparing |
| A knob measures flat | Possibly real — some kernels are insensitive to it. Also possibly the knob degraded silently (e.g. RT priority on a non-RT kernel) | Check the knob actually engaged before concluding it does nothing |
| **Photon→memory grows without bound** (300 ms, 685 ms, still climbing) while every other span is healthy and nothing is dropped | The bridge is stamping frames from a clock that is not the one this host measures arrivals with. **On a two-host bench this is usually the OTHER host's clock**: the bridge has one time base, the two hosts end up in one PTP domain, and BMCA elects one grandmaster for both. If that host's `phc2sys` is dead, its clock free-runs and *this* host inherits the error | Check the **other** host: `systemctl is-active hsb-ptp4l hsb-phc2sys`. See `docs/findings/ptp_two_hosts_one_bridge.md`. **Run one bridge host at a time** |
| Photon→memory is large *and* rock-steady | Steadiness proves nothing — a constant clock offset is perfectly steady. This is what made a bad clock look like a queue draining at the rate it fills | Do not reason from the std. `scripts/ptp_vs_latency.py` puts the FPGA's offset next to the latency on one timeline |
| Photon→memory *below* the sensor readout time (e.g. 12 ms when readout is 15.85 ms) | Impossible as a latency — a span cannot be shorter than the readout it contains. It is accumulated clock offset, in the direction that makes the host clock run behind | Trust `readout` (`tm − t0`), which is stamped entirely by the bridge and cannot drift |
| `t0` comes back as a small number (tens of seconds) rather than an epoch time | The bridge has **no PTP at all** and is running a counter from reset. `PTP_SYNC_STAT=0x0` and `FPGA_PTP_OFM=0` | Some host must master PTP toward the bridge. Note `FPGA_PTP_OFM == 0` means *no sync*, not *perfect sync* |
| Frames seem impossibly late but nothing has the memory to hold them | Do not infer — measure. `--latency-probe` steps the sensor gain and `scripts/probe_latency.py` finds which frame the change lands in. ~2 frames = the frames are on time and the timestamps are lying | The pixel probe beats any timestamp argument, because the timestamp is the suspect |
| Numbers drift over a session, or an A/B will not reproduce | GPU clocks not locked, so the governor is moving underneath the measurement. Locks are runtime-only, so a reboot silently reverts a machine that has no boot unit installed | `systemctl is-active determinism-clocks.service`, then check the clocks themselves; see `determinism-lab-setup` |

## Two habits that save the most time

**Check the platform difference first.** When something works on one machine and not another,
compare capability before reading code: which receivers are linked (`nm -C` on the binary), what
the image supports, whether there is a display, whether the kernel is RT. Most bugs here live in
that seam.

**Expect the second bug.** Fixing one problem routinely exposes an older one it was masking — a
data path that starts working for the first time adds real load, and load finds shallow buffers.
After any fix, re-run the smoke test across every host rather than only the case you fixed.
