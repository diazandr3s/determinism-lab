# Architecture and contracts

## Controller boundary

The browser communicates only with a loopback standard-library Python server. The server owns
registry/API state, OpenSSH control, collection, validation, and benchmark persistence. `labctl`
uses the same registry and public API but owns clean-device deployment and lifecycle postconditions.

OpenSSH is an adapter, not a protocol reimplementation. This preserves enterprise aliases, keys,
ports, agents, and jump hosts across controller operating systems.

## Target boundary

Targets contain an exact checksummed deployment generation, one pinned container image,
target-built native applications, target-built TensorRT engines, and versioned results. Source
edits flow one way from the controller. Deployment verifies a complete staging generation before
activation and retains the prior managed generation; build, model, and result directories survive
source replacement.

Operators and agents must not deploy, build, smoke, probe, open remote logs, or start another
workload during benchmark capture. The dashboard suppresses its own readers and probes during a
quiet capture, but there is not yet one shared per-device operation mutex spanning dashboard and
standalone `labctl` processes. That cross-process exclusion is a residual release risk, so the
instructional boundary is deliberate rather than a claim of mechanical mutual exclusion.

The application graph depends on two primary C++ interfaces:

- `CaptureSource`: constructs capture/preparation operators and reports effective geometry,
  tensor naming, source, and transport.
- `GpuWorkload`: constructs an optional antagonist independently of the capture implementation.

Single-process and distributed applications consume the same validated run request and must emit
the same effective manifest contract. The shared request schema enforces each selected
application's declared source and workload subsets; metric qualification treats undeclared
application metrics as unavailable rather than assuming every application emits the global set.

## Descriptor catalog

`catalog/catalog.json` is the versioned inventory of applications, sources, workloads, metrics,
and platform qualification. Backend startup validates referential integrity and publishes the
catalog to the browser. The browser renders capabilities from descriptors rather than host IDs.

Descriptors state identity and supported relationships. Executable behavior remains in typed
adapters:

- application runner adapter;
- source probe and C++ factory adapter;
- metric emitter/decoder and aggregation rules.

## Identity and readiness

`host_id` is a recyclable one-byte wire slot and is never historical identity. Every registry
entry has an immutable `device_uuid`; queue entries and results snapshot it. Removing a device can
free the slot without allowing a replacement device to inherit its history.

Readiness is component-based: connectivity, prerequisites, source probe, deployment, immutable
image identity, each topology and binary digest, each engine plus its target/path/digest, image
mode, clocks, platform qualification, metric-level PTP state, and smoke outcomes. This lets an
unknown experimental device replay the engine it actually built instead of borrowing a known
family's path. `setup_complete` exists only as a legacy UI compatibility alias and does not prove
full qualification.

Operational/platform readiness is distinct from measurement qualification. A known device with a
clean deployment, configured clocks, current components, and both load-smoke topologies can be
operationally ready. An HSB row still has to prove PTP lock and bounded offset from that run's
immutable sidecar for validity and diagnosis, but PTP does not resolve the RoCE receiver-event
semantics. HSB source-timestamp → memory therefore remains experimental. The same-FPGA-clock
sensor-readout duration (`tm - t0`) is the comparison-grade physical-source metric.

## Measurement data flow

1. A validated run request reaches the launcher.
2. C++ parsing rejects unknown or unrealizable options.
3. The source and workload factories resolve effective behavior.
4. The application atomically writes its validated effective-configuration and provenance
   manifest before graph execution. Additive sidecar-v1 evidence includes V4L2 FOURCC, CUDA MPS
   requested/active state, and the realized Green Context SM split; older v1 sidecars lacking
   these fields remain inspectable but are classified legacy/unverified.
5. Graph execution emits critical records and, when requested, AI-role records. Those records are
   the durable activation evidence; viewer activation currently remains unknown, so rows that
   request a viewer are invalid rather than comparison-grade.
6. The collector validates schema, manifest compatibility, frame identity, timestamp presence and
   ordering before arithmetic.
7. Fixed-sample benchmark capture uses effective FPS to derive its deadline, snapshots both role
   files after settle, and preserves the AI cumulative admission-counter interval alongside its
   accepted latency samples.
8. A result bundle snapshots summaries, manifest/schema/provenance, raw records when available,
   logs/readiness evidence, and checksums.

Requested/effective mismatches fail before a row is accepted. Missing metadata is invalid rather
than converted to zero or an unsigned sentinel.

The comparison/deadline span is the full same-clock `t2 - t1` Critical Host Path. `tf` is stamped
after asynchronous preparation enqueue, so `tf - t1` and `t2 - tf` are exported as experimental
handoff diagnostics, not completed-preparation and kernel-only durations. Distributed AI begins
after UCXX receive and lacks upstream sender/network drop accounting; its accepted-work metric is
therefore topology-local experimental evidence.

## Failure isolation

- A controller doctor failure makes no target connection.
- A target doctor failure causes no prerequisite installation.
- Deployment rejects local symlinks and incomplete inputs before transfer, rejects remote
  symlinks, and verifies every managed file before activation.
- Image replacement, target downloads, and sudo/service changes require independent approvals.
- Collector readers are cancellable and supervised; removing a host must terminate all readers.
- Quiet capture suspends both critical and AI streams/probes and transfers only bounded
  post-snapshot fixed-N windows once. The first post-snapshot AI acceptance is an excluded drop
  counter baseline; AI samples are not claimed to be frame-paired with critical samples.
- Persistence uses atomic replace and preserves recoverable previous generations.
- Successful standalone lifecycle commands atomically update registered component identities;
  upstream changes mark dependent applications, engines, or smoke evidence stale.
