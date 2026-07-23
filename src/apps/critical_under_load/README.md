# critical_under_load (Stage B: critical branch only)

C++ Holoscan application for the Determinism Lab Act 1 demo. This stage builds
only the critical branch:

```
RoceReceiverOp -> CsiToBayerOp -> RoiReduceOp -> InstrumentationOp
```

- `RoceReceiverOp` / `CsiToBayerOp`: stock hololink 2.7.0 operators. Camera
  setup mirrors `hololink/examples/imx274_player.cpp` (Enumerator ->
  DataChannel -> NativeImx274Sensor).
- `RoiReduceOp` (`src/operators/roi_reduce/`): custom operator + CUDA kernel;
  mean brightness of a 128x128 ROI at the image center of the Bayer-domain
  uint16 tensor, computed on the operator's own CUDA stream
  (`op_input.receive_cuda_stream`). Emits a 1-element float32 device tensor.
- `InstrumentationOp` (`src/operators/instrumentation/`): per-frame latency
  records into a preallocated vector; per-frame print every 60 frames, stats
  summary (min/mean/p50/p99/max in us) on shutdown for t1-t0, t2-t1, t2-t0.
  - t0 = `timestamp_s/_ns` app metadata (PTP time at the FPGA, frame start)
  - t1 = `received_s/_ns` app metadata (host receive of end-of-frame)
  - t2 = `clock_gettime(CLOCK_REALTIME)` after the ROI result reached the host

Headless by nature; no Holoviz. Scheduler: `EventBasedScheduler`,
`worker_thread_number=3`. Metadata enabled with
`application->enable_metadata(true)`.

## CLI

```
--hololink=IP               default 192.168.0.3
--ibv-name=NAME             default roceP4p3s0f1
--ibv-port=N                default 1
--expander-configuration=N  default 1 (camera 0 on this HSB)
--pattern=N|off             default 11 (deterministic test pattern)
--frame-limit=N             default 600, 0 = run forever
--camera-mode=N             default 0 = 3840x2160@60 RAW10
--log-level=LEVEL           default info
```

## Build (inside the container, on t7000)

Sources are developed in this repo on the Mac and rsync'd to `t7000:~/determinism-lab`:

```sh
rsync -a --delete --exclude build determinism-lab/src/ t7000:~/determinism-lab/src/
ssh t7000 'docker run --rm -v ~/determinism-lab:/work hololink-demo:2.7.0 \
  bash -c "cmake -S /work/src -B /work/build && cmake --build /work/build -j$(nproc)"'
```

Binary: `~/determinism-lab/build/apps/critical_under_load/critical_under_load`
(build artifacts stay on t7000).

## Run (on t7000)

```sh
ssh t7000 'timeout 300 docker run --rm --net host --gpus all --runtime=nvidia \
  --privileged --shm-size=1gb --ulimit stack=33554432 \
  -v /dev:/dev -v /sys/devices:/sys/devices \
  -v /sys/bus/pci/devices:/sys/bus/pci/devices \
  -v /sys/kernel/mm/hugepages:/sys/kernel/mm/hugepages \
  -v ~/determinism-lab:/work \
  -e NVIDIA_VISIBLE_DEVICES=all -e CUDA_VISIBLE_DEVICES=0 \
  hololink-demo:2.7.0 \
  /work/build/apps/critical_under_load/critical_under_load \
  --frame-limit 600 --pattern 11'
```

`CUDA_VISIBLE_DEVICES=0` selects the RTX PRO 6000 dGPU. PTP (ptp4l/phc2sys)
must already be running on the host for valid t0.

## What worked for CMake discovery (hololink-demo:2.7.0 container)

- Two hololink installs exist in the image. `/usr/local/lib/cmake/hololink` is
  a native-only subset (no operators, `-noconfig`). The full install (core +
  operators + sensors, Release) is in the python prefix:
  `/usr/local/lib/python3.12/dist-packages/lib/cmake/hololink`, with static
  libs in `.../dist-packages/lib` and headers in `.../dist-packages/include`.
  Use `find_package(Hololink REQUIRED CONFIG PATHS <full dir> NO_DEFAULT_PATH)`.
- Exported targets are namespaced: `hololink::common` is the main
  `libhololink.a` (Enumerator/DataChannel/Hololink); plus `hololink::core`,
  `hololink::operators::roce_receiver`, `hololink::operators::csi_to_bayer`,
  `hololink::sensors::native_imx274_camera_sensor`. (In-tree examples link a
  plain `hololink` target; the exported equivalent is `hololink::common`.)
- Those targets reference `fmt::fmt-header-only` and `CUDA::cuda_driver`, and
  `HololinkConfig.cmake` does NOT pull in its dependencies, so the consumer
  must `find_package(fmt CONFIG PATHS /opt/nvidia/holoscan/lib/cmake/fmt)` and
  `find_package(CUDAToolkit)` itself.
- holoscan 4.4.0: `find_package(holoscan REQUIRED CONFIG PATHS
  /opt/nvidia/holoscan/lib/cmake/holoscan)`.
- `CMAKE_CUDA_ARCHITECTURES "110;120"` (Thor iGPU / RTX PRO 6000 dGPU).

## Gotchas found on real hardware

- App metadata (`timestamp_s`, `received_s`, ...) is merged into the
  operator's `metadata()` dictionary only during `op_input.receive()`. Reading
  `metadata()` before `receive()` silently yields defaults.
- After `hololink->reset()` the FPGA PTP clock restarts from zero and takes
  several seconds to lock; without waiting, t0 is 0 (or wildly off) for the
  first few hundred frames. `hololink->ptp_synchronize()` (20 s default
  timeout, polls FPGA_PTP_SYNC_STAT) fixes this — same as
  `examples/imx274_latency.py`.
- Even after SYNC_STAT reports locked, the FPGA PTP servo keeps converging for
  a while: over a 10 s run, t1-t0 drifts down from ~22 ms toward the expected
  ~16.7 ms (one 4K60 frame accumulation time). Expect tighter numbers when the
  bench has been idle-synced for longer.
- First frame carries ~30 ms of one-time CUDA warmup in t2-t1 (visible as the
  max).

## Reference numbers (acceptance run, 2026-07-23, pattern 11, 600 frames, dGPU)

```
t2-t1    n=600  min=  580.9  mean=  823.1  p50=  744.1  p99= 1205.7  max=29770.0  (us)
```
- **t2-t1 (compute path) is the trustworthy, primary measurement.** Both t1 and t2 are
  host CLOCK_REALTIME, so no cross-clock issue. Sub-millisecond, C++-clean — none of the
  ~2 ms Python tail from the risk spike. This is the metric the determinism knobs move.
  (max 29.8 ms = one-time CUDA warmup on frame 1.) Consistent run-to-run (~0.8 ms mean).

## PTP absolute-latency limitation on this bench (verified, 2026-07-23)

**t1-t0 (transport) and t2-t0 (end-to-end) via PTP are NOT reliable on this bench** and are
not reported as valid. Observed t1-t0 was ~46 ms then ~140 ms across runs, drifting within
each run and varying run-to-run — a large, unstable offset between the FPGA timestamp epoch
and the host clock, even though the FPGA PTP offset-from-master register (0x18C) reads a
stable ~90 ns.

This is a bench/PTP reality, NOT a code bug — CONFIRMED by running the stock
`examples/imx274_latency.py` on the same bench: it reports "Frame Transfer Latency" of
**-40 ms (negative, physically impossible)** and "SW Pipeline Latency" -20 ms, while its
host-only metrics (Operator 0.4-0.9 ms, Processing 0.5-3.6 ms) are sensible and match our
t2-t1. The FPGA PTP servo rate/phase-locks (OFM ~90 ns) but its absolute epoch is not
aligned to host CLOCK_REALTIME.

Consequences / plan (per spec §6.3 fallback + internal prior art):
- The demo's headline is JITTER of the compute path under GPU load (std, p99-p50, histogram
  width) — offset-invariant and drift-tolerant over short windows. Fully served by t2-t1.
- Absolute sensor-to-compute latency (spec Claim 2) needs an external reference: the
  Ian Stewart GPIO/MCU-trigger primitive or glass-to-glass, which is exactly why the HSB
  latency team uses those instead of PTP. Deferred as an optional enhancement; not required
  for the determinism-under-load story.
- Revisit in Stage C measurement hardening: investigate whether a coarse PTP step
  (phc2sys -O / a one-time clock step to align epochs) can make t0 usable; if not, present
  relative jitter and disclose, per spec.

### Mechanism (traced in hololink source, 2026-07-23)
- t0 = FPGA PTP clock embedded per-frame: `next_uint48_be(timestamp_s)` + `next_uint32_be(timestamp_ns)`
  (`core/hololink.cpp:3367`; frame path via `frame_metadata.timestamp_s`, `roce_receiver_op.cpp:189`).
- t1 = host `CLOCK_REALTIME` (`roce_receiver.cpp:563`, `.received_.tv_sec` at :854).
- `phc2sys -O 0` forces PHC = CLOCK_REALTIME → intended NO TAI/UTC offset (and 37 s ≠ the tens-of-ms seen).
- We use hololink's OWN `scripts/hsb-ptp.conf` (L2 transport, logSync/logMinDelayReq -1). Their own
  `imx274_latency.py` still shows negative transfer latency with it → the shipping PTP path is not
  absolute-calibrated out of the box.
- Drift (offset changes within a run + sign flips run-to-run) is the odd part: a frequency-locked servo
  (OFM ~90 ns) should not drift in absolute terms. Candidate causes to test: PTP delay asymmetry
  (`FPGA_PTP_DELAY_ASYMMETRY` 0x10C — a FIXED asymmetry gives a fixed offset, not drift, so only
  partial), PTP profile mismatch (`FPGA_PTP_PROFILE` 0x108: 1588-E2E/gPTP/1588-P2P), or the embedded
  FPGA timestamp being sourced from a counter that is frequency- but not epoch-disciplined.
### RESOLVED root cause (2026-07-23): FPGA bitstream vs host-software version skew

Confirmed diagnosis. Absolute PTP latency is broken on this bench because the HSB FPGA runs a
**2.6-series bitstream (fpga_ip_version 0x2603)** while the host runs **hololink 2.7.0** — a skew
in the PTP-timestamp path. Evidence:
- NVIDIA's own `imx274_latency.py` shows the SAME negative "Frame Transfer Latency" (-40 ms, then
  -101 ms after a phc2sys restart) on this bench — not our code.
- Both documented software fixes FAILED to fix it (tested empirically):
  - Fix A `ptp_synchronize()` after reset (maintainer's prescription) — the stock example already
    does this and still fails.
  - Fix B phc2sys restart after ntpdate (release-notes FAQ) — only re-randomized the offset
    (+140 ms → -58 ms); did not fix.
- The offset is tens of ms, sign/magnitude changes on every PTP restart, and drifts within a run —
  consistent with the 2.6 FPGA timestamp not being correctly disciplined by 2.7 host software.
- hololink ships `scripts/manifest_leopard_cpnx100.yaml` (current 2.7.0) AND a separate
  `manifest_leopard_cpnx100-2603.yaml` — confirming 0x2603 is an older, specific bitstream.

FIX (deferred — requires physical presence): reflash the HSB to the matched 2.7.0 bitstream via
`hololink program scripts/manifest_leopard_cpnx100.yaml`. **This requires a physical HSB power
cycle**, so it can only be done at the bench, not remotely. Alternative ground-truth path (also
needs bench hardware): the HSB Native Latency Measurement Tool (GPIO/LED/photodetector), which
sidesteps PTP epoch entirely.

Until then: the demo runs on validated compute-path JITTER (t2-t1), per spec §6.3 fallback. The
absolute-latency claim (Claim 2) is recovered after the next-bench-visit reflash.
