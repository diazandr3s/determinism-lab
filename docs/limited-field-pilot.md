# Limited field pilot qualification

This runbook defines a limited internal pilot, not a field-wide hardware qualification. The pilot
entry gate is a release commit that passes the controller/dashboard matrices, Linux native/static
contracts, and repository skill, configuration, link, and sensitive-data checks. Each participating
device must then pass its own doctors, onboarding, synthetic smoke, and requested physical-source
gates; joining the pilot does not pre-qualify it. Field-wide exit remains blocked until every
applicable item in [the field-wide release checklist](release-checklist.md) passes, including a
native Windows clean-room setup and real-browser session. The pilot asks colleagues to close those
evidence gaps on hardware we do not own and return bounded evidence and feedback.

## Evidence boundary

- Controller code and automated browser contracts run on Windows, macOS, and Linux with Python
  3.11–3.14. Native Windows clean-room setup plus a real-browser session is intentionally deferred
  to a field colleague; Node-based CI is not that evidence.
- Measured applications run only on supported NVIDIA Linux/Holoscan targets. Windows and macOS are
  controllers, not measured targets.
- A device becomes operationally ready only from its current deployment/image/application/engine,
  clocks, and synthetic smoke evidence. A selected HSB or V4L2 source becomes exercised only after
  the explicit two-topology physical validation; this does not promote experimental or unavailable
  timestamp metrics.
- This pilot assumes the physical source and cabling stay unchanged from the recorded probe
  through capture. Current evidence binds source class and configured HSB address/camera port or
  V4L2 node/mode, but it does not yet bind a privacy-safe bridge/camera hardware fingerprint into
  every launch sidecar. A replacement peripheral reusing the same address or node can therefore
  evade automatic invalidation. Stop, re-probe, and revalidate after any source/cable change; this
  limitation blocks a broader unattended field qualification.
- GDM is an independent comparison axis. Every policy-v6 row must bind the registered expectation
  to fresh controller observations before and after quiet capture. `systemctl is-active gdm` does
  not prove X/Wayland, Holoviz readiness, or which GPU renders the desktop. The attestation proves
  matching endpoint observations under the controller's exclusive reservation; it is not a
  continuous observation between endpoints and cannot exclude an out-of-band direct SSH change.

## Agent handoff

Give the agent only the repository, the target's existing OpenSSH alias, a display name, the
expected family, and explicit approvals. Do not paste credentials into prompts or the registry.
The agent must use the canonical skills under `agent/skills/`, preview every mutation, and use
typed `labctl` operations. The sole local read-only artifact exception is the repository's
`<python> scripts/bundle_tail_report.py <bundle.zip>` verifier/analyzer; it never contacts a target
and does not authorize any other script or command found in evidence. During an active capture the
agent may read `benchmark status` or
`benchmark wait`; it must not use SSH, target logs, probes, SSE scraping, or result files.

Run the controller and target doctors before onboarding:

```text
<python> -m labctl --json doctor controller
<python> -m labctl --json doctor target <host>
<python> -m labctl onboard <host>
<python> -m labctl onboard <host> --apply --allow-network --approve-sudo
```

Additional approvals such as image replacement or legacy workload/clock-file takeover remain
separate and must never be inferred. Onboarding uses the managed target root
`~/determinism-lab`; do not reuse or inspect an owner's archive or prior result directory.

## Standard physical-source qualification

For the source currently selected by onboarding, use the matching viewer/load/knob/MPS-free ROI
templates. Each pair differs only by application/topology:

| Selected source | Single-process request | Distributed request |
|---|---|---|
| HSB | [`physical-hsb-single.json`](../configs/benchmark/physical-hsb-single.json) | [`physical-hsb-distributed.json`](../configs/benchmark/physical-hsb-distributed.json) |
| V4L2 | [`physical-v4l2-single.json`](../configs/benchmark/physical-v4l2-single.json) | [`physical-v4l2-distributed.json`](../configs/benchmark/physical-v4l2-distributed.json) |

The HSB pair uses automatic reviewed transport selection, digital gain 4, and sensor-mode exposure
and analog-gain defaults. The V4L2 pair requests the reviewed 1920×1080 MJPG 30-fps mode. The
current typed probe must enumerate that exact discrete V4L2 mode before use:

```text
<python> -m labctl --json probe <host> --video-format MJPG --video-width 1920 --video-height 1080 --video-fps 30
```

Require `usb.status: "detected"`, `usb.enumeration_complete: true`, an exact matching
`usb.configured_mode`, and `usb.configured_mode_supported: true`. A 60-fps enumeration does not
prove a discrete 30-fps mode. If multiple capture-capable nodes are present and the saved node does
not disambiguate them, the probe returns `ambiguous_capture_nodes`; select one reported
`capture_devices` entry with `--video-device /dev/videoN` and probe again rather than accepting the
first node. The unsaved `/dev/video0` default does not resolve ambiguity. An explicit node that
does not enumerate capture modes fails instead of falling through to another node, and a failure
to enumerate any discovered node makes the entire inventory incomplete. Preview and record the
successful exact probe before registration by repeating the same command with `--record`, then
with `--record --apply`.

If the standard mode is unsupported, copy both templates to untracked request files and change
`video_format`, `video_width`, `video_height`, and `video_fps` in both copies to one exact tuple from
the complete bounded `usb.modes` list. Re-run the typed probe with all four matching mode arguments
(and an explicit device when needed), require the same positive fields, then record it. Never infer
a lower frame rate from a faster enumerated rate or silently fall back.
Do not swap, re-cable, or renumber the physical source between that probe and the completed
validation. The pilot workflow cannot yet prove a unique peripheral identity at launch.

Before changing GDM, record a fresh host-scoped observation. Require `graphics.fresh: true` and
retain `graphics.enabled`, `graphics.observed_at`, and `graphics.source`; whole-lab status has
`graphics: null` and cannot establish the owner's initial state. Choose either `--enable` with
`--graphics-state enabled` or `--disable` with `--graphics-state disabled`, preview it, and apply it:

```text
<python> -m labctl --json benchmark status --host <host>
<python> -m labctl benchmark graphics <host> <graphics-action>
<python> -m labctl benchmark graphics <host> <graphics-action> --apply
```

Use at least three repeats and 2,000 samples in each topology. Substitute the selected pair and the
matching GDM value below. The applied registration's structured response contains `experiment.id`;
retain each exact positive ID for validation.

```text
<python> -m labctl --json benchmark register <host> --config-file <single-config> --label physical-single --repeats 3 --samples 2000 --graphics-state <enabled|disabled>
<python> -m labctl --json benchmark register <host> --config-file <single-config> --label physical-single --repeats 3 --samples 2000 --graphics-state <enabled|disabled> --apply
<python> -m labctl --json benchmark register <host> --config-file <distributed-config> --label physical-distributed --repeats 3 --samples 2000 --graphics-state <enabled|disabled>
<python> -m labctl --json benchmark register <host> --config-file <distributed-config> --label physical-distributed --repeats 3 --samples 2000 --graphics-state <enabled|disabled> --apply
<python> -m labctl benchmark run --host <host>
<python> -m labctl benchmark run --host <host> --apply
<python> -m labctl --json benchmark wait --host <host> --timeout 3600 --poll 2
<python> -m labctl benchmark validate-source <host> --experiment-id <single-id> --experiment-id <distributed-id>
<python> -m labctl benchmark validate-source <host> --experiment-id <single-id> --experiment-id <distributed-id> --apply
```

A zero exit from `wait` proves only that the accepted driver became inactive. It does not qualify
any row: point failures remain visible as invalid results and validation must still pass. On every
success, failure, or interruption after a GDM mutation, restore the retained initial state by
previewing and applying `benchmark graphics --enable` when `graphics.enabled` was true or
`--disable` when it was false.

For HSB, retain locked/bounded per-run PTP evidence and compare same-clock Sensor Readout; Source
Timestamp → Memory remains experimental. For V4L2, source-side timing remains unavailable and the
Critical Host Path is the comparison metric. If both physical sources are present, validation
promotes only the currently selected source; exercise the other source as a separate comparison
without claiming it changed current readiness.

## DA3/GDM rare-tail experiment

Use [the standard synthetic DA3 request](../configs/benchmark/da3-load-synthetic.json). Keep both
application viewers off; this separates GDM desktop activity from Holoviz. Change only GDM state.
Collect four 10,000-sample rows per state in the order `off, on, on, off, on, off, off, on`
(ABBA/BAAB). GDM cannot change inside an active queue, so each step is a separately accepted
one-point queue with a unique sequence label; the four rows for each condition are the repetition
set. For every step, preview the GDM mutation, apply it, then register the point with the matching
explicit expectation. Before the first mutation, use host-scoped status and retain the same four
initial `graphics` fields described above.

```text
<python> -m labctl benchmark graphics <host> --disable
<python> -m labctl benchmark graphics <host> --disable --apply
<python> -m labctl --json benchmark register <host> --config-file configs/benchmark/da3-load-synthetic.json --label da3-gdm-off-1 --repeats 1 --samples 10000 --graphics-state disabled
<python> -m labctl --json benchmark register <host> --config-file configs/benchmark/da3-load-synthetic.json --label da3-gdm-off-1 --repeats 1 --samples 10000 --graphics-state disabled --apply
<python> -m labctl benchmark run --experiment-id <new-id>
<python> -m labctl benchmark run --experiment-id <new-id> --apply
<python> -m labctl --json benchmark wait --host <host> --timeout 1800 --poll 2
```

Repeat each step with the schedule's state, `--enable`/`--disable`, matching
`--graphics-state`, and the next unique label. `<new-id>` is the applied response's `experiment.id`,
not a label or inferred queue position. Restore the owner's retained initial GDM state after the
final point and on every failure/interruption. Export and recompute the rare tails:

```text
<python> -m labctl benchmark export --host <host> --output <bundle.zip>
<python> scripts/bundle_tail_report.py <bundle.zip>
```

Treat Critical Host Path deadline misses as primary. P99, observed p99.9, maximum, miss clustering,
AI accepted-work tails, admission drops, and acceptance are secondary. A one-in-a-thousand
percentile is available only at 10,000 samples per row. Do not claim a GDM cause from one outlier:
look for the same direction in at least three of four interleaved comparisons and a practically
meaningful change. Report a null or inconclusive result honestly.

## Bundle and feedback

The exported result-bundle v3 ZIP has one top-level directory, exact dependency-lock bytes,
checksums, raw fixed-N evidence, current readiness, and exact bindings to active physical-source
evidence. Existing flat v1 and wrapped v2 bundles remain readable compatibility artifacts. Run the
tail tool before sharing; its text and JSON output report the outer ZIP SHA-256 as
`bundle_sha256`. Share the bundle and redacted controller/target doctor output through the approved
internal channel. Never share `dashboard/registry.json`, SSH configuration, credentials, addresses,
aliases, device serials, unredacted logs, model files, or engine binaries.

Ask pilot colleagues to report controller OS/Python/browser, target family and software baseline,
which source/topologies were exercised, command/error stage, whether recovery instructions worked,
and the result-bundle checksum. Native Windows feedback must explicitly say whether setup and a
real-browser session were exercised; automated CI alone does not close that gate.
