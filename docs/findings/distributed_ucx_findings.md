# Distributed (UCX) app — first run, 2026-07-26

> **Status: historical/superseded.** The 86× result below applies to the removed Holoscan-fragment
> AppDriver experiment, not the supported `critical_path_distributed` UCXX process topology. Both
> current topologies are release-critical and must pass smoke tests.

> ## THE CODE IS GONE (2026-07-29)
>
> `src/apps/critical_distributed` has been deleted. It was kept "for reference" for three days
> after `critical_ucxx` superseded it, which in practice meant a third copy of the ingest chain
> that every capability change had to keep compiling and that nothing ever ran — the exact
> arrangement that lets copies drift out of sync unnoticed.
>
> Nothing is lost. The finding is this document, and it is the part worth keeping; the fragments
> implementation is in git history if anyone wants to see it again. Commands below refer to a
> binary that no longer builds.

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
   container to the selected dGPU by its runtime-discovered UUID (`GPU-<redacted>`) and scheduling
   succeeds.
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

Read from the vendored holohub sources
([`external/operators/ucxx_send_receive/README.md`](../../external/operators/ucxx_send_receive/README.md)
and `external/operators/ucxx_send_receive/ucxx_endpoint.cpp`).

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

---

# RESOLVED (2026-07-26): UCXX works, and the fragment criticism STANDS

`critical_ucxx` (two ordinary Holoscan apps + holohub UCXX operators) is working and measured.

| build | p50 | std | max | AI load during measurement |
|---|---|---|---|---|
| single-app | 1.05 ms | 0.24 | 2.36 | 36% GPU |
| **UCXX distributed** | **1.06 ms** | 0.34 | 2.14 | **36% GPU, 188 W, separate process + container** |
| Holoscan fragments | 90.56 ms | 5.09 | 102.75 | — |

The critical path is statistically indistinguishable from single-app while Depth Anything
saturates the same GPU from another process. Transport confirmed from `UCX_PROTO_INFO`:

```
rendezvous data send from cuda/GPU0 to cuda
  1..inf | zero-copy flushed write to remote | cuda_ipc/cuda
```

Genuine CUDA IPC zero-copy — no host round trip.

## The criticism of exclude_cuda_ipc_transport_on_igpu() is REINSTATED

I had said I would withdraw it if CUDA IPC turned out to be unavailable on this hardware. **It is
available** — demonstrated above, dGPU, IGX Thor, two separate containers. So Holoscan's blanket
disabling of CUDA IPC for any application on an iGPU-bearing platform *is* too broad: it costs a
~86x regression on exactly the hardware where distributed Holoscan should shine, for a condition
(iGPU present) that does not imply the application uses the iGPU. Worth raising alongside the
holoinfer NVBug.

## Operational requirements — get these wrong and it silently degrades

1. **Containers need `--pid=host`, not just `--ipc=host`.** CUDA IPC validates the peer process.
   Without a shared PID namespace, `cuda_ipc` is never instantiated — it appears **zero** times in
   the UCX log — UCX silently falls back to the RoCE NIC, and every receive dies with:
   ```
   ibv_reg_mr(address=0x..., length=16588800, access=0xf) failed: Bad address
   failed to register address 0x... (cuda) on md[6]=roceP4p3s0f1: (md supports: host)
   ```
   because that NIC's memory domain cannot register device memory. **Adding `--pid=host` was the
   single change that took the AI branch from 0% GPU to fully working.**

2. **Leave `UCX_TLS=all`.** UCX selects `cuda_ipc` by itself once `--pid=host` allows it.
   Hand-restricting to `cuda_ipc,cuda_copy,sm,self` removes every active-message-capable transport
   and the endpoint handshake fails outright with `no am bcopy`. If restricting at all, keep `tcp`
   for the control path.

3. **`buffer_size` must be >= the true payload** (16,588,800 for a packed 4K 16-bit Bayer frame),
   or every receive fails with `Message truncated`.

## Upstream bug found in the vendored operators

`serialize_tensor.cpp`, `buildTensorHeader(const holoscan::Tensor&)` multiplied strides by
`bytes_per_element`. But `holoscan::Tensor::strides()` **already returns bytes** — the SDK header
says so explicitly:

> "unlike `DLTensor.strides`, the strides this method returns are in number of bytes, not elements
> (to be consistent with NumPy/CuPy's strides)."

So every stride was inflated by `bytes_per_element`: a packed 4K Bayer frame was described as
`(15360, 4, 4)` / 33,177,598 bytes instead of `(7680, 2, 2)` / 16,588,800, and `BayerDemosaicOp`
rejected the reconstructed tensor as non-row-major. Note the sibling `nvidia::gxf::Tensor` overload
is correct (GXF strides are bytes and it does not multiply). Fixed locally; worth an upstream PR.

## Two methodology errors of mine, recorded so they are not repeated

- Early runs reported "GPU 0%" partly because `--frame-limit` expired (~33-50 s at 60 fps) before
  the GPU was sampled at 75 s — I was measuring an app that had already exited. Fixed by removing
  the frame limit and asserting the container is still running at sample time.
- I twice reasoned about transport selection from incomplete log reading instead of grepping for
  whether the transport was instantiated at all. `grep -c cuda_ipc` returning 0 is the fast,
  unambiguous check.
