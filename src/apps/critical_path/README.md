# `critical_path`

`critical_path` is the single-process reference application used by Determinism Lab. For field
setup, builds, deployment, and benchmark execution, follow the
[repository guide](../../../README.md); this file only documents the native application boundary.

The application builds one measured spine for every supported source:

```text
CaptureSource -> frame preparation -> PrepStampOp -> critical kernel -> InstrumentationOp
                              \-> optional Depth Anything antagonist and viewers
```

`CaptureSource` selects HSB (`roce`, `sockets`, or explicit `coe`), V4L2, or synthetic ingest at
runtime. The critical kernel is `off`, `roi`, or `nbody`. The distributed executable uses the same
capture, workload, instrumentation, scheduler, and knob libraries, but moves the AI branch and
viewers into UCXX-connected processes.

## Measurement contract

Every run sidecar declares `determinism-lab/timestamps/v1` and the clock and event semantics of
each field. The binary layout stays stable, but the contract makes a necessary distinction between
the clock used to measure a duration and the epoch used to serialize its endpoints:

- `t1` is sampled by the repository's `ArrivalStampOp` immediately after the source receiver; it
  deliberately replaces any vendor-specific `received_*` value. The operator samples a paired
  host-realtime/host-monotonic anchor at that graph boundary.
- Host durations use only `CLOCK_MONOTONIC`. `tf` and `t2` are serialized as
  `t1 + monotonic_delta`, so arithmetic survives NTP/PTP wall-clock steps. The comparison/deadline
  duration is the complete `t2-t1` host path. Because `tf` marks asynchronous preparation enqueue,
  `tf-t1` and `t2-tf` are experimental handoff diagnostics, not completed-preparation and
  kernel-only durations.
- On HSB, `t0` and `tm` preserve the FPGA PTP frame and payload timestamps. Consequently
  `tm-t0` is a same-clock span, while `t1-t0` is a cross-clock timestamp observation. PTP evidence
  is necessary for diagnosing alignment but insufficient for comparison-grade elapsed latency;
  the HSB metric remains experimental because the receiver event semantics are unresolved.
- On synthetic input, scheduling (`t0`) and payload completion (`tm`) are measured monotonically
  and projected onto the same `t1` epoch anchor. On V4L2, `t0` and `tm` are explicitly absent.
- AI accepted-work latency is an independent host-monotonic duration; it is never derived from
  epoch subtraction. Distributed admission occurs after UCXX receive, so that topology is not
  compared with the single-process pre-workload endpoint as end-to-end AI latency.
- Frames missing a valid frame index, anchor, or consistently ordered monotonic stamps are dropped
  and counted. There is no fallback to vendor receive metadata or a fresh realtime sample, and
  missing values are never encoded as unsigned maxima or epoch-sized gaps.
- The AI completion operator propagates CUDA synchronization failures instead of publishing a
  latency for an unfinished result.

Every metrics run has an atomically published JSON sidecar containing a run UUID, immutable device
identity, effective source/transport/geometry/FPS/deadline, topology, active load/viewers/knobs,
engine and executable SHA-256 values, source revision/dirty state, verified deployment-content
SHA-256, immutable container digest, GPU UUID/name, CUDA driver version, kernel release, and wire
version. HSB manifests also carry the verified start offset and cold/warm PTP status; cold timeout
or failed warm-lock verification aborts the run. A requested K1 or K3 must activate or the run
fails. K4 is reserved but not implemented and is rejected.

`manifest_complete` means that effective configuration and provenance fields passed validation;
it is not an activation claim. The collector proves critical/AI execution from valid records.
Viewer activation has no durable native signal yet and is reported as unknown, never inferred from
the manifest.

## Native CLI

Run `critical_path --help` for the authoritative option list. The supported source model is:

```text
--source roce --transport auto|roce|sockets|coe
--source v4l2
--source sim --sim-transport memory|pcie|udp|tcp
```

Unknown options, unique-prefix abbreviations, invalid source/transport combinations, missing load
engines, unsupported knobs, and unrealizable SM partitions fail before measurement. When metrics
are enabled, the field launcher also supplies `--device-uuid`, `--image-id`, `--git-revision`,
`--git-dirty`, `--deployment-manifest-sha256`, `--binary-sha256`, and (for load runs)
`--engine-sha256` plus the exact catalog identity `--ai-model=DA3-SMALL|DA3-BASE`. Model identity
is deliberately separate from the engine filename; no-load sidecars carry an empty `ai_model`.

Do not copy an individual binary or invoke a device-specific Docker command from this document.
The repository onboarding/launcher flow deploys the matching source tree, submodules, image,
engine metadata, and runtime flags as one versioned unit.
