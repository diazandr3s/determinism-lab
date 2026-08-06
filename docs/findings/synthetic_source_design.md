# Simulated sensor data: investigation and design

**Question.** Can the Determinism Lab measure a machine that has neither a Holoscan Sensor Bridge
nor a USB camera attached — and can the frame size and the transport carrying it be dialled?

**Answer: yes, and it is a small change.** One new `CaptureSource`, one new operator, one line in
the factory. Everything downstream — the catalogued metrics, the kernels, the knobs, the charts, the
benchmark driver — is untouched. That is the capture-layer refactor paying for itself; the
"how many files does a new ingest cost" number is at the bottom of this note.

---

## 1. What the capture layer already guarantees

`CaptureSource` (src/capture/capture_source.hpp) is the whole contract:

| It must answer | Why a synthetic source can |
|---|---|
| `compose()` → prepared + tee attachment points | it builds its own operators like any other |
| `wire_bytes()` | it *chooses* the payload size, so it knows it exactly |
| `source_code()` | needs one new `Source` enum value |
| `frame_width/height()`, `bayer_format()`, `tee_tensor_name()` | all facts it decides |

And the measurement spine reads four metadata keys, written by whichever operator produced the
frame (`src/operators/instrumentation/instrumentation.cpp:167`):

```
timestamp_s/ns   t0   frame start          ("photon")
metadata_s/ns    tm   end of readout
received_s/ns    t1   resident in memory
frame_number
```

Nothing in that list is sensor-specific. A generator can supply all four.

## 2. The property that makes this more than a stand-in

On the HSB path **t0 and tm come from the FPGA's clock and t1 from the host's**, so photon→memory
is elapsed time *plus* however far two free-running crystals have drifted — 0.36–2.6 ppm on this
bench, which is what made that span read 330 ms with the bridge behaving perfectly
(`clock_drift_not_bridge_backlog.md`).

A synthetic source stamps **all four in one clock**. So on this path:

```
tm - t0    generation ("readout")     drift-free
t1 - tm    transport                  drift-free
t1 - t0    photon -> memory           drift-free  <-- not true on any other front-end
```

That makes the synthetic path the one where Source Timestamp→Memory is a same-anchor elapsed duration,
which is worth having as a reference even on a machine that *does* have a sensor bridge: it is the
control case for the drift argument.

The webcam path, by contrast, has no t0 at all and reports photon→memory as unavailable.

## 3. Two axes, as asked

**Size.** `--sim-width/--sim-height`, or `--sim-bytes N` to dial the payload directly. Bytes wins
when given: the width is held and the height derived, so the frame stays a real image and every
downstream operator keeps working. The achieved size is printed and reported, because rounding to
a whole row means the request and the result differ slightly and a silent difference is how a
transport study gets a wrong x-axis.

**Transport.** Four, chosen to span the interesting range on ONE machine:

| `--sim-transport` | Path | What it measures |
|---|---|---|
| `memory` | fill straight into device memory | the floor: no copy, no syscall |
| `pcie` | fill pinned host memory → `cudaMemcpyAsync` H2D | the staging copy every non-RDMA front-end pays |
| `udp` | sender thread → loopback datagrams → pinned host → H2D | kernel network stack, lossy |
| `tcp` | same, `SOCK_STREAM` | kernel network stack, reliable, with its own queueing |

These are deliberately the same four numbers a real front-end decomposes into, so the synthetic
path is not a toy: `memory` is what a perfect DMA-into-GPU receiver would look like, `pcie` is the
webcam and the socket receiver, and `udp`/`tcp` add the stack the HSB's `LinuxReceiverOp` pays.

Not built, but the interface has room: `rdma` (loopback RC queue pair) would complete the set on a
machine with an idle ConnectX. Left out because "available in the build is not evidence it works
on the wire" — the same lesson CoE taught.

## 4. Honesty constraints

**The generator must not flatter itself.** Two decisions carry that:

- **t0 is the SCHEDULED frame instant, not the moment the thread woke up.** Stamping after waking
  hides every scheduling delay inside the source and the span measures nothing. A real sensor's
  photons arrive on the sensor's schedule, not on ours.
- **The bytes are actually written, every frame, by a CUDA kernel with a frame-dependent pattern.**
  A `cudaMemset` or a reused buffer would make `memory` transport look free and would feed the
  critical kernel a constant, so the ROI mean and the N-body seed would stop varying and the
  measured path would stop being a sensor→compute path.

**Frame prep is real, not skipped.** The synthetic graph carries the same `FormatConverterOp`
passthrough the V4L2 path uses, so the t1→tf span is a genuine measurement rather than a
structurally-zero chart. The alternative — emitting the final tensor directly — would leave one of
the four rows empty and quietly make the platform incomparable.

**Falling behind is visible.** If generation cannot keep up with the requested rate, frames come
out late and `t1 - t0` grows, which is the correct signal. Only when it falls more than a full
period behind does it resync and log a drop, so the source cannot silently spiral into measuring
its own backlog — the failure mode the HSB FPGA's egress buffer taught us to watch for.

## 5. What it does NOT claim

It is not a sensor model. There is no lens, no exposure, no rolling shutter, no photon noise, and
the "readout" time is however long a CUDA kernel takes to fill a buffer — not 15.8 ms of IMX274
line-by-line readout. Numbers from `--source sim` answer *"what does this machine's compute path do
when frames of size X arrive over transport Y"*, and they must not be quoted as sensor latency.
The dashboard labels the path `sim` everywhere for that reason.

## 6. Extensibility scorecard

What adding a whole new ingest path actually cost, file by file — the point of the exercise:

| Layer | Files touched | Nature |
|---|---|---|
| the source itself | `capture/synthetic_source.{hpp,cpp}`, `operators/synthetic_capture/*` | **new code, unavoidable** |
| selection | `capture/capture_factory.cpp` | +1 branch |
| build | `capture/CMakeLists.txt`, `operators/synthetic_capture/CMakeLists.txt` | +1 source, +1 subdir |
| config surface | `capture/capture_source.hpp` | +5 fields in `CaptureConfig` |
| wire | `common/metrics_wire.hpp` + generated `metrics_wire.py` | +1 enum value, no layout change |
| launcher | `scripts/run_app.sh` | +1 branch, +4 env vars |
| apps | `options.{hpp,cpp}`, both `main.cpp` | flags only; **no graph changes in either app** |
| dashboard | `platform_profile.py`, `control.py`, `index.html` | labels + a source choice |

The line that matters: **neither application's `compose()` changed.** A new front-end did not
require touching the measurement graph, the kernels, the knobs, or the four charts — which is
exactly the claim the capture-layer refactor was making, tested against a case it was not designed
around.

The one seam that did bite is the one the code already warns about: `options.hpp` says every flag
`run_app.sh` passes must also be *accepted* by `critical_path_distributed`, because glibc resolves
unknown long options by prefix and a missing entry eats the next argv token instead of erroring.
That comment was written after `--load` became `--load-core`; it applied verbatim here.
