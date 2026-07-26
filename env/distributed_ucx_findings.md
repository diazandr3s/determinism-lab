# Distributed (UCX) app — first run, 2026-07-26

`critical_distributed` had never been executed. It now runs end to end, and the result is a
clear negative: **the design as scaffolded is not viable on IGX Thor.**

## How to run it (this was not obvious)

Two containers, host network, driver first:

```
docker run -d --name dist-critical <args> critical_distributed \
    --driver --worker --fragments critical --address localhost:10000 --frame-limit 900
# wait for the driver to bind, THEN:
docker run -d --name dist-ai <args> critical_distributed \
    --worker --fragments ai --address localhost:10000
```

Three things had to be fixed before it would start at all:

1. **Order matters.** The `ai` worker exhausts 10 connect retries and exits if the driver is not
   already listening. Start the driver first.
2. **`--gpus all` / `NVIDIA_VISIBLE_DEVICES=all` breaks fragment scheduling.** With the Thor iGPU
   visible, the driver fails with `GetFragmentInfo failed: Device with  not found.` and tears down
   both workers, because `nvmlDeviceGetMemoryInfo` is `Not Supported` on the iGPU. Pin the
   container to the dGPU by UUID (`GPU-929f3918-...`) and scheduling succeeds.
3. **The app's own `getopt_long` must ignore Holoscan's distributed flags** (`--driver`,
   `--worker`, `--fragments`, `--address`), or it prints `unrecognized option '--address'` and
   leaves `idx` stale. Fixed with `opterr = 0` and skipping `'?'`.

With those, both fragments launch, PTP converges, the camera configures, the DA3 engine loads in
the AI fragment, and `ucx_transmitter.cpp:172 Connection established` confirms the cross-fragment
link is up.

## The result

| | p50 | std | max | frames |
|---|---|---|---|---|
| single-app (`critical_under_load`) | **1.05 ms** | 0.24 | 2.36 | 612 |
| distributed (UCX fan-out) | **90.56 ms** | 5.09 | 102.75 | 13 |

~86x worse. Frame rate collapses from 60 fps to roughly 1/6 fps, and the critical fragment's
scheduler emits ~3,500 `Deadlock detected after dispatch due to external event` warnings.

The spike breakdown says where it goes: **all of it is in `upstream` (t1 -> instrumentation
entry)** — the host pipeline — while `gpu_sync_wait` stays ~5 us. The GPU is idle; the critical
fragment's scheduler is blocked.

## Root cause

```
[info] [app_driver.cpp:114] Disabling CUDA IPC with UCX_TLS=^cuda_ipc
```

From `AppDriver::exclude_cuda_ipc_transport_on_igpu()`. Holoscan disables CUDA IPC for the entire
application whenever the platform has an integrated GPU. **IGX Thor always does** — even when every
fragment is pinned to the dGPU and the iGPU is not visible to the container at all.

Consequence: the cross-fragment hop is not a device-buffer handover. Each 4K Bayer frame
(3840*2160*2 = **16.6 MB**) is copied device -> host -> device, ~1 GB/s at 60 fps, synchronously on
the critical fragment's scheduler.

Setting `UCX_TLS=all` in the container environment does **not** override this — Holoscan rewrites
the variable. (The SDK does contain a warning string for the case where a user-set `UCX_TLS` does
not exclude cuda_ipc, so some override path may exist; the plain env var is not it.)

## Ways forward — none yet tried

a. **Shrink the cross-wire payload.** Send the AI branch's already-resized tensor
   (714*714*3 float = 6.1 MB, or 1.5 MB as uint8) instead of the full 4K Bayer frame — 10-40x less
   data. But that moves demosaic + resize *into* the critical fragment, which is the GPU work we
   were trying to move out. Has to be measured both ways.
b. **Keep CUDA IPC on IGX Thor when no fragment uses the iGPU.** Worth raising with the Holoscan
   team alongside the holoinfer NVBug — the iGPU-based exclusion looks too broad for a dGPU-pinned
   application, and IGX Thor is exactly the platform where distributed Holoscan should shine.
c. **Non-blocking / drop-oldest transmit**, so a slow AI fragment cannot stall the critical
   scheduler. Needed regardless, but does not address the copy cost.

## Implication for the demo

Until one of these lands, the **single-app build with green contexts (K3) is the better isolation
story on this hardware**, and the "Distributed Apps" dashboard button should stay disabled. Wiring
it now would expose a control that makes the headline number 86x worse.

This is a genuinely useful result for the field-enablement story — "we tried process isolation and
measured why it does not pay off on this platform" is a stronger teaching point than not having
tried. It is also the second IGX-Thor-specific Holoscan limitation this project has hit.
