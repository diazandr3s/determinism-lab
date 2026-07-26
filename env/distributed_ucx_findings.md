# Distributed (UCX) app — first run, 2026-07-26

> ## CORRECTION (2026-07-26, after user review)
>
> **This document measures the WRONG architecture.** It uses Holoscan's built-in *distributed
> fragments* (`make_fragment` + cross-fragment `add_flow` + `--driver/--worker`), not the
> **UCXX operators** (`UcxxSenderOp` / `UcxxReceiverOp` / `UcxxEndpoint`) from holohub, which is
> what was actually asked for.
>
> The 86x regression below is a property of the **AppDriver/fragment** path specifically. Its root
> cause, `AppDriver::exclude_cuda_ipc_transport_on_igpu()`, lives in **AppDriver** — and the UCXX
> operators do not use AppDriver at all. Each side is just a normal Holoscan app. That code path
> never runs, so the CUDA IPC kill does not apply.
>
> The conclusion "process isolation does not pay off on this platform" was therefore
> **over-generalised and is withdrawn.** What the run below legitimately establishes is narrower:
> *Holoscan distributed fragments are unusable for this workload on IGX Thor*, plus three real
> startup bugs. See "Why UCXX should not have this problem" at the end.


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


---

# Why UCXX should not have this problem (assessment, 2026-07-26)

Read from the holohub sources (`operators/ucxx_send_receive/README.md`, `ucxx_endpoint.cpp`).

| | Holoscan fragments (what was measured above) | UCXX operators (what was asked for) |
|---|---|---|
| Orchestration | `AppDriver` + workers, gRPC handshake, fragment scheduling | **none** — two ordinary Holoscan apps |
| CUDA IPC | **force-disabled** by `exclude_cuda_ipc_transport_on_igpu()` | that code never runs; `ucxx_endpoint.cpp` is explicitly written *for* `UCX_TLS=all` |
| Transmit | synchronous on the critical fragment's scheduler | **async**, bounded by `max_in_flight` (default 1) |
| Backpressure | none — a slow consumer stalls the critical path | `blocking=false` (default) **drops** sends rather than stalling |
| Startup | driver-before-worker ordering, NVML-on-iGPU crash, getopt clash | none of these exist |

Three specific things in the UCXX design directly address what broke here:

1. **No AppDriver, so no CUDA IPC kill.** This is the whole 86x. `exclude_cuda_ipc_transport_on_igpu()`
   is an AppDriver method; with UCXX there is no driver, so nothing rewrites `UCX_TLS`.
   `ucxx_endpoint.cpp` goes further — it does a deliberate TCP out-of-band address exchange
   *specifically* so that "UCX can negotiate and enable all available transports correctly...
   (e.g. CUDA not being used even when it is the best option)". Same node, same GPU is the ideal
   CUDA IPC case: the payload can be a pointer handoff rather than a 16.6 MB round trip.

2. **Async sends with `max_in_flight`.** The sender does not block the calling operator's
   scheduler, which is exactly where all 90 ms of our regression sat (`upstream`, host pipeline,
   with `gpu_sync_wait` ~5 us).

3. **Drop-on-stall is built in.** `blocking=false` "drains inputs and drops sends while
   disconnected", and inputs beyond `max_in_flight` are dropped. That is OPEN QUESTION 4 and
   remedy (c) from the fragment write-up, already solved in the operator.

### Caveats — this is reasoning, not yet a measurement

- The README is careful: zero-copy holds "where possible", and UCX "may also internally stage/copy
  depending on configuration, message size, and transport support". CUDA IPC is not guaranteed;
  it has to be verified on this box.
- `UcxxReceiverOp` needs a fixed `buffer_size`, so the payload size must be decided up front.
- Requires HSDK >= 3.9.0; we are on 4.4.0.
- Payload choice still matters. If CUDA IPC engages, sending the full 4K Bayer frame may be nearly
  free and the demo keeps the clean "AI branch owns demosaic+resize" split. If it does not engage,
  fall back to sending the resized tensor.

### Bonus property worth having

With UCXX the two apps are genuinely independent processes — the AI app can be started, killed, or
restarted without touching the critical app. For a live demo that is strictly better than the
fragment model, where the driver tears down every worker when one fails (which is exactly what we
saw with the iGPU NVML failure).
