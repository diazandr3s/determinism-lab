# Capture paths per platform, and what we learned getting there

Written 2026-07-27. Covers the ingest (capture) work: which front-end each machine can build and
actually run, what was wrong before, and the open questions for the sensor-bridge team.

> **Current implementation note (2026-08-06):** the release-critical applications now select a
> shared `CaptureSource` factory at runtime and fail closed when the deployed image/binary cannot
> realize the requested source/transport. The inventory below is dated bench evidence, not the
> current support matrix or a claim that one receiver is still compiled into each application.

## Validated capture paths

"Built" = the receiver is linked into the binary on that host. "Runs" = frames measured
end-to-end through the dashboard. Verified from the binaries (`nm -C`), not from intent.

| Platform | Front-end | Built | Runs | Notes |
|---|---|---|---|---|
| **IGX Thor T7000** | RoCE (RDMA) | yes | **yes — default** | 41 RoCE symbols in the app binary; the only host whose image ships the RDMA userspace |
| | UDP sockets | yes (capture lib) | not exercised | available as fallback |
| | V4L2 webcam | yes | not exercised | no webcam attached |
| | CoE | **no** | – | image has only `linux_coe_receiver`, not the FuSa capture stack |
| **IGX Thor Mini** | UDP sockets (`LinuxReceiverOp`) | yes | **yes — default** | 44 symbols; genuinely has no RDMA hardware (no mlx5, nothing in lspci) |
| | CoE (P1772B) | yes (capture lib) | **no — bridge sends nothing** | host stack fully verified; see below |
| | V4L2 webcam | yes | not exercised | |
| | RoCE | **no** | – | no RDMA hardware at all |
| **DGX Spark (GB10)** | V4L2 webcam | yes | **yes — default** | 1080p30 MJPG; the only front-end cabled today |
| | RoCE (RDMA) | **yes (new)** | not yet — **not cabled** | image rebuilt with the RDMA userspace; ConnectX-7 present but not wired to the HSB |
| | UDP sockets | yes (capture lib) | not exercised | |
| | CoE | **no** | – | image has only `linux_coe_receiver` |

Two things from that investigation remain worth reading, with the historical/current boundary
made explicit:

**The removed legacy app bound one receiver at compile time.** At the time,
`critical_under_load` selected its receiver with `#ifdef HAVE_ROCE`, so its T7000 binary contained
RoCE and no sockets path (`linux=0`). The shared `capture` library demonstrated the required
runtime model by building every receiver the image supported:

| host | capture lib contains |
|---|---|
| T7000 | roce + sockets + v4l2 |
| Mini | **coe** + sockets + v4l2 |
| Spark | roce + sockets + v4l2 |

**Availability is a build question; selection is a runtime one.** The current `CaptureSource`
factory preserves that distinction. Conflating them is what made the Spark appear permanently
“not RoCE-capable” below and what a compile-time `#ifdef` could not express.

## CoE, properly tested at last (2026-07-29)

The earlier CoE conclusion was reached from a run that **could not have received a frame either
way**: `FusaCoeCaptureOp` declares `Parameter<uint32_t> timeout_` with no default, `HsbSource`
never set it, and the graph died at activation with `MetaParameter: value for 'timeout' is not
set`. The bridge was never asked for anything.

With that fixed (`Arg("timeout", 1000)`), the host stack now completes end to end:

```
CoE: interface=mgbe0_0 bridge mac=00:00:5e:00:53:01     <- read from enumeration metadata
configure: start=41152, bytes_per_line=5120, width=3840, height=2160, format=1
Opened NvFusaCapture channel 4
configure_coe: Enabling 1722 COE: channel=4, frame_size=11100352, pixel_width=5120
[error] CoE capture failed (error = 5)
```

and the kernel:

```
capture-coe-channel coe-chan-0: CoE capture status failed: -110
[RCE] CoE: close mgbe=0 chan=4 irq=154
```

**So the original conclusion survives a fair test.** Everything host-side works — the NIC and bridge
MAC come out of enumeration automatically, the FuSa channel opens, DMA and IRQ are allocated, the
1722 CoE enable is written to the bridge — and then `-110` (`ETIMEDOUT`): nothing arrives.

The difference is that it is now *evidence* rather than an assumption. Previously we could not
distinguish "the bridge sends nothing" from "our graph never started". Now the host side is
demonstrably complete and the bridge is demonstrably silent.

Incidental confirmation: the bridge MAC here (`00:00:5e:00:53:01`) is the same one observed
answering PTP on this port, so enumeration and the PTP client agree about which device this is.

## What we learned

### 1. `HAVE_ROCE` was never detecting what its message claimed

Our cmake said *"no roce_receiver target here (no RDMA NIC)"*. It was really detecting *"this
container has no RDMA userspace"*. Measured:

| host | libibverbs in image | roce_receiver exported |
|---|---|---|
| T7000 | 2 | yes |
| Mini | 0 | no |
| Spark | 0 | no |

Perfect correlation. The Spark has a ConnectX-7 **and** libibverbs on the *host* — but neither in
its *image*. Message corrected.

### 2. The image build decided RoCE support from a cable

`docker/build.sh` probes `/sys/class/infiniband/` **at image-build time** and passes the result
as `--build-arg IBV_DEVICES`. The Spark's ConnectX is not cabled, so that directory is empty, so
the RDMA packages were skipped — and the decision is then frozen into the image until someone
rebuilds. Plugging the cable in changes nothing on its own.

There is a **second, independent gate**: `python/setup.py` sets `-DHOLOLINK_BUILD_ROCE` by
probing `/sys/class/infiniband` *inside the docker build*, where it is never populated. So even
with libibverbs installed, the RoCE receiver is not built. Notably hololink's own
`CMakeLists.txt` would get this right — it defaults the option to `ibverbs_FOUND` — and
`setup.py` explicitly overrides that to OFF.

Both are arguably upstream bugs: **a containerised build cannot detect host RDMA**, and there is
no supported way to build a RoCE-capable image ahead of cabling. Worked around locally with
`docker/build-roce.sh` (honours a pre-set `IBV_DEVICES`) plus a one-line `setup.py` patch; the
original `build.sh` is untouched and `setup.py.orig` is kept on the Spark.

Result: the Spark's image now exports `roce_receiver`, the app builds against it, and smoke
still passes 15/15. It will select RoCE at runtime once the ConnectX is cabled — **no rebuild**.

### 3. Sensor format values must come from the sensor

`bayer_format` was hardcoded to `3` (GRBG) where the IMX274 reports RGGB (`1`), and
`pixel_format` to `0` (RAW_8) where every 60 fps mode is RAW_10 (`1`). Wrong CFA phase
reconstructs colour from the wrong neighbours; wrong pixel format mis-scales the optical-black
correction. Both now read from the camera.

### 4. `ImageProcessorOp` works IN PLACE

It writes through `input_tensor->pointer()` and re-emits the same entity. Three of them hung off
one fan-out, so the same frame was corrected up to three times, racing. Enabling a *viewer*
silently changed the pixels the *critical path* measured. Now corrected once, fanned out after.

### 5. Static per-host tables go stale, silently and repeatedly

Four separate bugs this project hit are the same bug:

| Static assumption | How it failed |
|---|---|
| `source` / `gpu_target` hardcoded in the sidecar | A socket-path host reported itself as RoCE + dGPU |
| GPU selection as "the one that is not integrated" | Distributed mode never started on an integrated-only host |
| `transport_available` from a per-host table | Would hide photon->memory once a webcam host gains a sensor bridge |
| `distributed` capability from a per-host table | Button greyed out on a host that runs the topology fine |

Every one was accurate the day it was written, carried a comment explaining why, and became
wrong when the machine changed. Nothing updates a comment.

The rule that keeps falling out: **where the machine can answer, ask it.** Whether a binary
exists, whether an RDMA device is present, which receiver is in the graph, what the run actually
used — all of these are cheap to probe and expensive to tabulate.

### 6. CoE needs nothing from a human

Interface and the bridge's MAC come from the enumeration metadata the app already has
(`interface`, `mac_id`) — the same source hololink's own player uses. A hand-typed MAC would be
a silent-wrong-answer risk, since a MAC-filter mismatch looks identical to a cabling fault.

## CoE on the Thor Mini — for the sensor-bridge team

**Summary: every software layer is verified working; the bridge transmits nothing.**

Reproduced with hololink's *own* reference app, none of our code:

```
python3 /usr/local/lib/python3.12/dist-packages/bin/fusa_coe_imx274_player.py \
    --hololink 192.168.0.2 --sensor 0 --headless --frame-limit 60 --camera-mode 0
```

What succeeds:

```
Interface: mgbe0_0        Local IP: 192.168.0.102
HSB IP:    192.168.0.2    HSB MAC:  00:00:5e:00:53:01
fusa_coe_capture_core.cpp:105 configure -- start=41152, bytes_per_line=5120,
                                           width=3840, height=2160, format=1
fusa_coe_capture_core.cpp:185 start     -- Opened NvFusaCapture channel 4
data_channel.cpp:282 configure_coe      -- Enabling 1722 COE: channel=4,
                                           frame_size=11100352, pixel_width=5120
```

So `configure_coe()` ran and wrote `enable_1722B = 1` to the FPGA.

Kernel side, also fine — channel, DMA and IRQ all allocated:

```
capture-coe-channel coe-chan-0: CoE chan added mgbe0_0 dmachan=4 num_desc=16384
[RCE] CoE: open mgbe=0 chan=4 pdma=4 irq=4
[RCE] [chan=4] Rx desc queued: start=0xfb9c0000 tail=0xfba00000 len=16384
[RCE] [MGBE0][PCH4] Enable PDMA IRQ
[RCE] [MGBE0][CH4] ENQ Activate
```

Then:

```
capture-coe-channel coe-chan-0: CoE capture status failed: -110      <-- ETIMEDOUT
[RCE] [MGBE0][CH4] Disable IRQ PDMA=4 hw_write_idx=0                 <-- ZERO frames written
RuntimeError: CoE capture failed (error = 5)
```

`hw_write_idx=0` means the MAC received no CoE frames at all.

**Environment**

- IGX Thor Mini, kernel `6.8.0-1019-nvidia-tegra-rt`, `tegra_capture_coe` loaded,
  `/dev/coe-chan-0` present
- HSB link on `mgbe0_0`, `192.168.0.102 <-> 192.168.0.2`, HSB MAC `00:00:5e:00:53:01`,
  device serial redacted before field-team publication
- hololink 2.7.0, Holoscan 4.4.0
- **The same bridge, same cable, streams fine over UDP with `LinuxReceiverOp`** — so the link,
  the camera and PTP are all healthy. Only CoE produces nothing.

**Questions**

1. Does the bitstream currently flashed on this HSB implement the 1722B/CoE packetizer? The docs
   say CoE is selected per sensor path via the `is_1722b` configuration bit; we can see the host
   write it, but we cannot tell from the host whether the FPGA acts on it.
2. If it is a firmware matter, which manifest/bitstream should we flash for CoE on this board?
3. Is CoE restricted to particular camera modes? We tested mode 0 (3840x2160 @60, RAW_10).
4. Is any additional bridge-side configuration required beyond `configure_coe()` — e.g. does the
   destination host MAC have to be programmed separately, or a CoE-specific egress enabled?
5. Should CoE and the UDP/RoCE data plane be mutually exclusive on one sensor path, and if so is
   there a reset/reconfigure step needed after a UDP run before CoE can start?

## Open

- CoE end-to-end: blocked on the above.
- Spark RoCE: blocked on cabling the ConnectX-7 to a sensor bridge. Everything else is ready.
- The apps do not yet use the `capture` layer; that is the next step of the refactor.
