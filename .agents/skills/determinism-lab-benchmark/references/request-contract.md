# Benchmark request contract

A benchmark request is the JSON object replayed as the dashboard's application start request. It
describes what the target should run. It does **not** contain the host, label, repeat count, sample
count, or an API `action`; those are registration arguments supplied by `labctl`.
Graphical Desktop is a staged run field: `graphical_desktop: true|false`. The launcher applies it
before each run and restores GDM ON after stop, failure, or benchmark completion. The legacy
`--graphics-state` registration option remains only as a compatibility assertion and must match
the JSON field.

Use real JSON types: booleans such as `false`, integer numbers without quotes, and strings for enum
values. Unknown fields are rejected locally/server-side; they are not an extension mechanism and
a misspelling can never silently disappear from the applied run.

The selected application's catalog subsets are executable constraints, not documentation only.
A request for a source or active workload outside that application's `source_ids` or
`workload_ids` is rejected in both preview and apply. Explicit `application_id` remains
unambiguous when more than one application shares a topology; the legacy `distributed` selector
is rejected when it cannot identify exactly one distributed application.

The capture deadline is a fixed transfer/cleanup allowance plus two nominal fixed-N windows at
the effective source FPS. This makes accepted large or low-FPS requests feasible instead of
guaranteeing a short result at a fixed 240 seconds. Such points can take hours; agents must show
the count/FPS and obtain the normal apply approval before starting them.

## Canonical minimal comparison request

This is a comparison-ready synthetic baseline. It states every setting that could otherwise vary
with a host's saved ingest defaults while leaving AI and platform-specific scheduling features off.

```json
{
  "application_id": "critical-path",
  "source": "sim",
  "sim_transport": "memory",
  "sim_width": 1920,
  "sim_height": 1080,
  "sim_bytes": 8294400,
  "sim_fps": 60,
  "sim_chunk": 8192,
  "kernel": "roi",
  "load": false,
  "show_camera": false,
  "show_depth": false,
  "knobs": "",
  "scheduling": {
    "schema": "determinism-lab/scheduling/v1",
    "scheduler": {
      "type": "event_based",
      "event_based": {
        "worker_threads": 3,
        "queue_stealing": true,
        "worker_postcheck_fastpath": true,
        "log_perf_stats": false
      }
    },
    "dispatcher": {"policy": "other", "cpu": null},
    "roles": {
      "critical": {"pool": "shared", "policy": "other", "cpu_set": []},
      "ai": {"pool": "shared", "policy": "other", "cpu_set": []}
    },
    "branch_flow": {
      "critical": {"mode": "backpressure", "capacity": 1},
      "ai": {"mode": "backpressure", "capacity": 1}
    },
    "pm_qos_latency_us": null
  },
  "mps": false,
  "graphical_desktop": true
}
```

`sim_bytes` is `1920 × 1080 × 4`; a positive byte count is authoritative and keeps the payload
identical even if a host has a different saved synthetic height. Keep `sim_width` and `sim_height`
too so the requested configuration remains readable in exported tables.

Save the object as `request.json`. Set `graphical_desktop` to `false` for a paired desktop-OFF
point; do not mutate GDM first. Preview and apply registration with the staged state:

Here and in other platform-neutral docs, use Python 3.11–3.14. On Windows select `py -3.14`,
`py -3.13`, `py -3.12`, or `py -3.11` explicitly rather than `py -3`; on macOS/Linux use a
`python3` whose version is `>=3.11,<3.15`.

```text
<python> -m labctl benchmark register <host> --config-file "request.json" --label baseline --repeats 3 --samples 2000
<python> -m labctl benchmark register <host> --config-file "request.json" --label baseline --repeats 3 --samples 2000 --apply
```

Registration accepts only 1–20 repeats and 100–50,000 samples; values outside those bounds are
rejected locally in both preview and apply mode. The standard comparison uses three or more
repeats and 2,000 samples. The file form is preferred over inline `--config` because it is the same
in PowerShell, Command Prompt, and POSIX shells and leaves a reviewable input artifact.

Interpret the exported metrics as follows: `critical_host_path = t2 - t1` is the same-clock
comparison and deadline span. `frame_prep_gpu_ns` is CUDA-event elapsed time from the
post-receiver stream dependency through completed preparation. It includes GPU scheduling and
contention and adds no synchronization. Zero/missing event evidence invalidates Frame Prep. The
`tf - t1` and `t2 - tf` handoff components remain technical diagnostics because `tf` marks
asynchronous preparation enqueue, not completion. AI is accepted-work latency;
distributed AI starts after UCXX receive and is not cross-topology end-to-end evidence.
CoE stamps `t1` after fused CSI conversion while RoCE/sockets stamp before separate conversion, so
the CoE critical host path is experimental for cross-transport comparison. A run with
`result_sync=false` changes the `t2` endpoint and invalidates the entire row for comparison.

## Common application fields

| Field | JSON type | Supported value and behavior |
|---|---|---|
| `application_id` | string | Stable benchmark-launchable ID from [`catalog/catalog.json`](../../../../catalog/catalog.json). Current launchable values are `critical-path` and `critical-path-distributed`; observe-only custom catalog entries are not valid benchmark IDs. Always set it in new requests. |
| `distributed` | boolean | Legacy topology selector. Omit it when `application_id` is present. If both are present they must agree. |
| `source` | string | `roce`, `v4l2`, or `sim`. This is the run-request vocabulary, not the catalog ID or observed receiver name. Always set it for a replayable experiment. |
| `kernel` | string | `off`, `roi`, or `nbody`; default is `roi`. |
| `bodies` | integer | N-body count, meaningful only for `kernel: "nbody"`. The request API accepts 4,096–524,288; the reviewed UI range is declared in the catalog. |
| `load` | boolean | Enables the Depth Anything V3 antagonist; default is `false`. |
| `ai_model` | string | `DA3-SMALL` or `DA3-BASE`; the catalog default is used when omitted. Meaningful when AI is enabled. |
| `ai_size` | integer | AI input size from 294 through 1,400, divisible by 14; default is 714. Meaningful when AI is enabled. |
| `show_camera` | boolean | Enables the camera viewer; default is `false`. Viewer activation is not durable evidence, so such a row is invalid until a native ready signal exists. |
| `show_depth` | boolean | Enables the depth viewer and therefore also enables AI; default is `false`. |
| `knobs` | string | New requests use this only for independent CUDA Green Context `k3`. Released requests containing `k1`/`k2` retain their exact legacy scheduling translation. Do not combine legacy `k1`/`k2` with the structured `scheduling` object. |
| `scheduling` | object | Complete versioned OS, Holoscan scheduler, operator-role, branch-flow, and PM QoS request described below. New comparison requests should state it explicitly. |
| `critical_sms` | integer | Requested critical-side Green Context SM count. On a reviewed platform it must be 1 through total-minus-1; omit it to use the reviewed default. The slider uses the profile's convenient grid, while the adjacent numeric field can request any exact whole-SM value in that range. Never round an exact request. The device runtime may reject either kind of request, which remains a failed run and is never silently replaced. Unknown platforms expose no K3 control until their total is reviewed. |
| `mps` | boolean | Requests the repository-owned CUDA MPS lifecycle; default is `false`. It is restart-gated and must be supported by the target. |
| `graphical_desktop` | boolean | Requested GDM state during this run. Defaults to `true`; `false` is temporary and is restored to ON after every terminal path. Viewers require `true`. |

The browser also stores display aliases such as `rtos`, `pin`, `greenctx`, `cam`, and `depth` in
its queue rows. They are not launcher controls and, when present, validation requires them to agree
with `knobs`, `show_camera`, and `show_depth`. In a hand-written request, omit the aliases and use
only the canonical fields.

Green Context partitions the CUDA stream pools, not CPU operator groups. In the standard
single-process application, the critical partition covers the source's CUDA capture/preparation
chain plus Frame Prep and the selected ROI or N-Body workload; the AI partition covers the DA3
preprocessing and inference chain. In distributed mode, the critical process creates and uses the
critical partition, while the AI process independently creates the same reviewed split and uses
the AI partition. CPU-only work, UCXX transport, and Holoviz viewers are not assigned to these
Green Context stream pools.

## Runtime scheduling and branch flow

`scheduling.schema` is `determinism-lab/scheduling/v1`. The object is complete and fail-closed:
unknown fields, undeclared application roles, duplicate or out-of-range CPUs, infeasible priority
relationships, and invalid Deadline tuples are rejected rather than clamped.

- `scheduler.type` is `event_based` or `greedy`. EventBased accepts `worker_threads` (1–256),
  `queue_stealing`, `worker_postcheck_fastpath`, and `log_perf_stats`. Greedy accepts only
  `check_recession_period_ms` (0–60,000). Operator pools and dispatcher controls are unavailable
  with Greedy because its execution model does not expose those worker-role controls.
- `dispatcher.policy` is `other`, `fifo`, or `rr`; FIFO/RR require priority 2–99. Optional `cpu`
  binds the dispatcher thread. Product policy requires a verified PREEMPT_RT kernel for every
  FIFO/RR/Deadline request. The dispatcher and operator workers are separate controls, but when
  an operator role uses FIFO or RR, the EventBased dispatcher must also use FIFO or RR and must
  have a strictly higher priority so ready work cannot be stranded behind the worker it manages.
- Each application-declared role (currently `critical` and `ai` for the standard apps) selects a
  `shared` or `dedicated` pool, policy `other`, `fifo`, `rr`, or `deadline`, and `cpu_set`.
  The critical role contains source/receiver, frame-preparation, selected critical-workload, and
  recorder operators; the AI role contains the non-graphics preprocessing, inference, and timing
  operators. A dedicated pool with an empty `cpu_set` has separate workers but no CPU affinity.
  CPU affinity and non-normal policies require a dedicated pool.
  In the dashboard, turning on explicit CPU pinning starts with editable CPU 5 for the EBS
  dispatcher, CPU 7 for the critical role, and CPU 9 for the AI role. Turning pinning off emits
  `null`/an empty set; the launcher never treats an omitted CPU as permission to choose one.
  FIFO and RR use only a priority (1–98) plus the optional dedicated-pool CPU set; RR does not use
  a runtime/deadline/period tuple. Both priorities must be lower than the dispatcher priority.
  Deadline has no priority and instead needs
  a dedicated nonempty CPU set and integer microseconds satisfying
  `runtime_us <= deadline_us <= period_us`. CPU numbers are validated against the target at run
  time; different dedicated roles cannot own the same CPU.
- `pm_qos_latency_us` is null (disabled) or 0–1,000,000. It is independent of scheduling policy
  and opens `/dev/cpu_dma_latency` for the lifetime of the application.
- Per-role `branch_flow.mode` is `backpressure`, `drop_new`, or `keep_latest`; capacity is 1–64,
  and `keep_latest` requires capacity 1. Backpressure is the comparison-ready default. Non-default
  flow modes currently execute as requested but remain diagnostic-only until offered, accepted,
  dropped-new, dropped-old, maximum-depth, and last-frame counters are exported and verified.

The launch sidecar records requested configuration, effective configuration, exact live-thread
scheduler/affinity observations, OS evidence, PM QoS evidence, and mismatch reasons. A requested
runtime configuration is comparison-grade only when `runtime_attestation.status` is `verified`
and requested scheduling equals effective scheduling. A mismatch or unavailable observation is
retained as diagnostic evidence; the launcher never substitutes a different policy silently.

Released requests without `scheduling` remain replayable. `k1` maps to the released FIFO-80
dispatcher/critical-worker plus PM-QoS-zero behavior, `k2` maps to the released CPU 5/7/9
affinities, and `scheduler`/`workers` retain the released EventBased settings. New requests must
not use those compatibility fields as a substitute for the versioned contract.

## Source-specific fields

Only include the block for the selected source. Physical cabling identity—the HSB address and
expander or the V4L2 device node—comes from the registered host and is intentionally not replayed
from an old experiment.

### Holoscan Sensor Bridge

Set `source` to `roce`; that value selects HSB even when its actual transport is ordinary sockets
or CoE.

| Field | JSON type | Supported value and behavior |
|---|---|---|
| `transport` | string | `auto`, `roce`, `sockets`, or `coe`. `auto` resolves on the target. A non-`auto` value is invalid for other sources. |
| `hsb_digital_gain` | integer | Native values `0`, `1`, `2`, `4`, `8`, `16`, `32`, or `64`; the reviewed UI exposes `0`, `2`, and `4`. Prefer this name over the legacy `digital_gain` alias. |
| `exposure` | integer | `-1` to retain the sensor-mode default, or 12–65,535. This is CLI-only until a reviewed useful range exists. |
| `analog_gain` | integer | `-1` to retain the sensor-mode default, or 0–65,535. This is CLI-only until a reviewed useful range exists. |

HSB source-timestamp to host-memory remains an experimental cross-clock observation; choosing a
transport does not promote it to latency. Compare the same-FPGA-clock sensor-readout span instead.
On the reviewed IMX274, values 0/1 are the same unity-gain step and later effective steps double
every two register values. The requested and effective register value is evidence; do not infer
the same response for another sensor.

### USB/V4L2 camera

Set `source` to `v4l2`.

| Field | JSON type | Supported value and behavior |
|---|---|---|
| `video_format` | string | One-to-four-character alphanumeric FOURCC, for example `MJPG`. |
| `video_width` | integer | 32–7,680 pixels. |
| `video_height` | integer | 32–4,320 pixels. |
| `video_fps` | finite number | 1–480 frames per second; fractional camera modes such as 29.97 are preserved. |

The registered `video_device` is used at launch. A request cannot redirect an old experiment to a
different `/dev/videoN` because that is current cabling, not a benchmark axis.

### Synthetic frames

Set `source` to `sim`.

| Field | JSON type | Supported value and behavior |
|---|---|---|
| `sim_transport` | string | `memory`, `pcie`, `udp`, or `tcp`. |
| `sim_width` | integer | 64–16,384 pixels. |
| `sim_height` | integer | 64–16,384 pixels when `sim_bytes` is zero or omitted. |
| `sim_bytes` | integer | 0–268,435,456 bytes. A positive value overrides height; the implementation rounds up to a whole RGBA row and reports the achieved geometry. |
| `sim_fps` | finite number | 1–1,000 frames per second. |
| `sim_chunk` | integer | 0–65,467 bytes per UDP datagram or TCP write. Zero means one whole payload request; UDP reports its protocol-safe effective maximum when necessary. |

Synthetic timestamps use one projected host-clock anchor. They are suitable for comparing the
compute path but are not physical sensor latency.
UDP is loss-prone and its requested receive buffer may be capped by the host. Use a payload/rate
where every compared transport completes the fixed sample window; a short UDP row is invalid, not
evidence that UDP is merely slower.

## Physical-source readiness baseline

Readiness promotion is intentionally narrower than an arbitrary physical benchmark. Create two
requests from one exact baseline: set `application_id` to `critical-path` in one and
`critical-path-distributed` in the other, with every other requested field identical. Use one
recorded HSB or V4L2 source, `kernel: "roi"`, and explicitly set `load`, `show_camera`,
`show_depth`, and `mps` to `false` and `knobs` to the empty string. Register each for at least three
repeats and 2,000 samples, run them, then pass the two resulting experiment IDs explicitly:

Set the same explicit `graphical_desktop` value in both baseline requests. The driver applies it
per run; each result still requires fresh matching pre/post-capture GDM observations.

```text
<python> -m labctl benchmark validate-source <host> --source <hsb|v4l2> --experiment-id <single-id> --experiment-id <distributed-id>
<python> -m labctl benchmark validate-source <host> --source <hsb|v4l2> --experiment-id <single-id> --experiment-id <distributed-id> --apply
```

Preview performs the full server-side check; apply repeats it under the device lease before
writing evidence. Imported JSON, a label, or browser selection alone cannot grant readiness. All
rows must belong to the current immutable device, reproduce exactly from retained raw records,
match current deployment/image/application/GPU/clock readiness, and carry one registered GDM
expectation with fresh matching pre/post observations. HSB additionally requires `ptp_locked: true`
with integer offset magnitude
below 10,000 ns on every row. Apply records readiness for the source named by those experiments.
HSB and V4L2 pointers are independent, so validating one does not erase unchanged evidence for the
other. `validated_sources` is the per-source authority; the legacy overall scope describes the
currently selected path. Validation does not change row qualification or promote HSB cross-clock
or V4L2 unavailable source metrics.

## Cross-field and evidence rules

- `application_id` is authoritative. Do not combine it with a conflicting `distributed` value.
- `show_depth: true` activates AI even when `load` is false. Set the intent explicitly rather than
  relying on that implication in a comparison matrix.
- Omit inactive source fields. In particular, a non-`auto` HSB `transport` with `source: "sim"` or
  `source: "v4l2"` is rejected.
- Omitted values inherit registered host defaults. That is convenient for an interactive demo but
  unsuitable for a cross-device claim; explicitly include every axis that must stay fixed.
- The benchmark records requested and effective configuration separately. A material mismatch,
  missing/invalid effective manifest, short fixed-sample set, missing requested AI evidence, or
  unlocked clock prevents comparison-grade use.
- Effective evidence includes resolved source/transport/geometry/FPS/FourCC and sensor controls,
  complete requested/effective scheduling plus runtime attestation and OS evidence,
  CUDA MPS requested/active state, and the realized critical/load Green Context SM allocation.
  `transport: "auto"` remains a requested rule; measured rows show whether it resolved to RoCE or
  sockets.
- Change one independent variable per comparison point and keep application, source, workload,
  sample count, settle policy, and clock policy fixed.

When adding a source or request field, update the catalog descriptor, bounded probe, executable
mapping, effective manifest, qualification, and positive/negative tests described in `AGENTS.md`.
Adding an undocumented JSON key alone does not make a runtime feature.
