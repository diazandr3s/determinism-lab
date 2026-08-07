# Limited field pilot

This is a supervised internal pilot, not a field-wide hardware qualification. It lets colleagues
exercise agent-assisted controller setup, device onboarding, application integration, physical
sources, benchmark capture, and evidence sharing on hardware the release team does not own.
Custom-application integration in this pilot means owner-reviewed, finite, observe-only host-span
artifacts; it does not mean arbitrary application lifecycle or benchmark automation.

Limited-pilot entry requires the complete repository suite on the release owner's controller,
Linux native/static contracts, skill and catalog checks, documentation links, sensitive-data
checks, and qualified reference-hardware smoke. The configured Windows/macOS/Linux CI matrix must
pass before merge or any field-wide claim; native Windows clean-room/browser execution remains a
pilot evidence objective. Each participating device must still pass its own doctors, onboarding,
both-topology synthetic smoke, and any physical-source validation it claims.

Field-wide exit remains governed by the
[maintainer checklist](release/release-checklist.md).

## Known pilot limitations

- Native Windows implementation and CI support exist, but a clean native Windows setup and actual
  browser session remain a pilot evidence objective rather than a completed field-wide gate.
- Measured applications run on NVIDIA Linux/Holoscan targets. Windows and macOS are controllers.
- An unfamiliar target remains experimental until its exact platform profile and hardware evidence
  are reviewed. If preflight finds no matching profile, onboarding stops for platform-owner-reviewed
  GPU mode/target, Hololink, and CUDA-architecture build values; agents must not infer them.
- HSB and V4L2 readiness are independent. Validating one does not qualify the other.
- Physical evidence records source configuration; V4L2 also verifies a privacy-safe endpoint
  fingerprint at launch. Unique HSB bridge/camera binding remains a field-wide gate. Any camera,
  bridge, port, cable, or mode change requires a new probe and validation.
- GDM state is a benchmark axis, not proof of viewer activation or GPU routing. Each comparison row
  binds fresh matching pre/post observations to its registered expectation.
- HSB source timestamp to host memory remains experimental. Use same-FPGA-clock Sensor Readout for
  a qualified HSB duration and Critical Host Path for host processing.
- Custom applications are limited to same-host, same-process host-monotonic spans with one recorder
  producer, synthetic input, and an already-built, clean committed owner-managed target Git
  workspace. Physical custom launch is deferred pending a reviewed source-open-receipt adapter;
  HSB/V4L2 remain reference-application capabilities. The dashboard displays only the newest
  finalized artifact per device, while Run/Stop, benchmark registration, physical-source readiness
  promotion, and bundle export remain unsupported.

## Release-owner qualification status

Target implementation commit `4b109e7` passed the limited-pilot T7000 gate on 2026-08-07 in a
newly created, owner-marked qualification home. The existing target `~/determinism-lab` and
archived benchmark artifacts were not adopted, read, or modified. Private evidence records all
device-identifying values; they are intentionally absent from this repository. The final
documentation/test successor must rerun the same complete local repository suite; configured CI
remains a pre-merge gate.

- The checked-in custom Holoscan fixture completed repeated approval-bound runs. The final run
  published 300 valid records with zero invalid or dropped records; the dashboard catalog and SSE
  collector exposed `example_source_to_sink`. Deliberate timeout testing left no temporary config,
  runtime directory, or container. An actual graphical browser interaction remains a pilot-user
  evidence item; automated browser contracts passed.
- A separate clean-context agent received only the short application prompt from the README. It
  selected the correct skills, passed the bounded inventory and plan validation, proposed exact
  endpoint semantics, and stopped at one grouped owner-confirmation question without edits or
  target access.
- Both reference applications and both pinned DA3 engines were built in the isolated home. Loaded
  synthetic smoke passed in single-process and distributed topologies with current deployment,
  image, executable, engine, device, and clock identities.
- The exact V4L2 MJPG 1920x1080 at 30 fps endpoint was explicitly selected after bounded
  multi-node enumeration. Single-process and distributed baselines each completed three 2,000
  sample repeats. All six rows were comparison-grade, with zero invalid, aborted, or deadline-miss
  rows; raw recomputation promoted readiness to `physical_and_synthetic`. The wrapped result-bundle
  v4 passed the repository verifier and is retained privately.
- A same-build DA3-BASE graphics A/B completed three 2,000-sample repeats per state. Both enabled
  and disabled arms had zero deadline misses; this run did not reproduce the earlier rare tail or
  support graphics as its cause. It is not p99.9 evidence: a follow-up needs at least 10,000 samples
  in each row.
- Graphics began disabled and was restored disabled. Reference workloads and qualification
  containers were inactive at handoff. The existing active clock service matched the reviewed
  T7000 profile through read-only runtime attestation; its unmarked service files were not changed.

Together with a passing complete local branch suite, this evidence is sufficient for a supervised
limited field pilot, not merge or field-wide release. Configured CI, native Windows
clean-room/browser evidence, a clean-device managed clock installation, additional target
families, and pilot-colleague application feedback remain open.

## Colleague handoff

Give the agent:

- this repository checkout;
- an existing OpenSSH alias or `user@IP` and a display name;
- expected device family when known;
- intended source: `auto`, `hsb`, `v4l2`, or `synthetic`;
- authorization only when the agent presents a specific mutation preview.

Do not put credentials, private keys, serial numbers, registry files, or archived benchmark paths
in the prompt. A suitable prompt is:

```text
Onboard my T7000 at field@192.0.2.20 as "Pilot T7000" using V4L2.
Use the repository skills, inspect first, and ask me only for approvals you need.
After both synthetic smoke topologies pass, run the standard physical qualification,
restore graphics state, and export a verified result bundle.
```

The agent must use typed `labctl` operations, preview every supported mutation, keep the dashboard
as a supervised foreground child, and stop it at handoff unless asked to leave it running. It must
not reuse or inspect an owner's archive or prior result directory.
Onboarding inventories the fixed `~/determinism-lab` root without listing private contents and
requires a separate owner-reviewed takeover approval if it is not already lab-managed.

For a colleague's application, start a separate agent conversation with only its trusted path:

```text
Add my Holoscan app at "<path>". Inspect it and propose useful latency spans.
Do not change code until I approve the endpoints.
```

After approval, ask the agent to use a separate branch/worktree for every repository it edits,
instrument the app, and show finalized results in the dashboard. The agent must prepare a
no-overwrite config before patching, retain the exact `config_sha256`, use
`src/common/host_span.hpp` or `labctl.host_span`, and add/test the observe-only catalog entry. It
then asks only for the registered target, home-relative owner-built workspace, executable
wrapper/binary, sample count, and typed arguments that it could not discover.

The app must already be built and committed in a clean, user-owned, non-group/world-writable Git
workspace below target home. Target Python 3.11–3.14 and Git are custom-only prerequisites.
Deployment supplies the fixed runner/catalog, not the app; the agent must not invent a generic
upload/build/shell path. Phase-1 custom execution uses synthetic input only. Its dry-run presents
full typed argv and bound target/device, deployment, clean app Git state, executable, config, plan,
source, and runtime-image identities. The request digest may confirm an apply only while every
bound input and inspected target state remains unchanged; otherwise the agent previews and asks
again. A successful response returns verified artifact and sidecar hashes. The owner wrapper owns
app/container startup, waiting, cleanup, and descendants. See
[adding an application](adding-an-application.md).

The controller device lease and target flock do not guarantee exclusion of another
controller/account or manual command. Externally reserve the target, restart the dashboard after
catalog generation, hard-reload the browser, and verify the exact application ID and newest
finalized artifact.

The release owner has exercised
`host-span-holoscan-example` from `examples/host-span-holoscan-python/` on T7000 using its checked-in
plan and owner-managed target wrapper before asking colleagues to diagnose their own apps. This
proves the real Holoscan custom route only; its
catalog entry declares `runtime_kind: "managed-hololink-container"`, and its wrapper consumes the
exact immutable image ID bound from current target readiness. Its experimental duration is not a
performance benchmark or cross-device baseline. The release-owner route is complete for candidate
`4b109e7`; colleagues should repeat it on their own targets and report the evidence listed below.
The remaining field-wide gates are tracked in the
[release checklist](release/release-checklist.md).

## Physical-source gate

Use the matching reviewed request pair:

| Source | Single-process | Distributed |
|---|---|---|
| HSB | [`physical-hsb-single.json`](../configs/benchmark/physical-hsb-single.json) | [`physical-hsb-distributed.json`](../configs/benchmark/physical-hsb-distributed.json) |
| V4L2 | [`physical-v4l2-single.json`](../configs/benchmark/physical-v4l2-single.json) | [`physical-v4l2-distributed.json`](../configs/benchmark/physical-v4l2-distributed.json) |

Each point requires at least three complete 2,000-sample repeats, identical settings except
application/topology, no viewers/load/knobs/MPS, current immutable component identities, locked
clocks, and fresh matching graphics observations. The validator re-decodes retained raw records
and writes immutable source-specific evidence before updating readiness.

For V4L2, enumerate every bounded node, resolve ambiguity explicitly, and record one exact
discrete device/FOURCC/resolution/FPS tuple before registration. For HSB, retain locked and bounded
per-run PTP evidence and keep one verified host/bridge clock topology throughout the queue.

The complete manual sequence is in the repository [README](../README.md#manual-physical-source-benchmark)
and the request contract is in [benchmark-request.md](benchmark-request.md).

## Capture discipline

Reserve one physical target to one controller for the complete queue. During fixed-sample capture,
use only bounded controller-local `benchmark status` or `benchmark wait`. Do not build, deploy,
probe, read target logs, transfer result files, use manual SSH, or start another workload.

Before a graphics mutation, retain a fresh host-scoped initial observation. Restore that state on
success, failure, or interruption. A successful wait proves only that the driver became inactive;
every result row and source validation must still pass.

## Bundle and feedback

For reference benchmarks, export result-bundle v4, run the repository's read-only
`scripts/bundle_tail_report.py` verifier, and share the ZIP plus redacted doctor output through the
approved internal channel. Its lab-generated logical device UUID is intentional provenance. Never
share the registry, SSH configuration, network addresses, aliases, credentials, unredacted logs,
models, engines, or hardware serials.

Custom `.hspan` pairs are not in that ZIP. Through the approved channel, hand off the owner-reviewed
application commit, catalog commit/diff, approved plan, `config_sha256`, and the response-verified
SHA-256 of both `.hspan` and sidecar. Redact network and hardware identifiers; the lab-generated
logical UUID in the sidecar may remain because it is required to bind the registered device.

Ask each colleague to report:

- controller OS, Python version, and browser;
- target family and software baseline;
- source and topologies exercised;
- whether a user application was integrated and where semantic review was needed;
- for a user application, whether the no-overwrite config/digest, exact source state and artifact
  outcomes, target workspace/wrapper contract, and newest-only dashboard discovery passed;
- first failing stage and whether recovery instructions worked;
- result-bundle SHA-256 for a reference benchmark, or both custom artifact/sidecar SHA-256 values;
- any question the agent asked that the skill should have answered itself.

Windows feedback must distinguish automated tests from a native clean-room setup and real-browser
session. Do not convert pilot participation into a broader qualification claim without the private
attestation described in [platform release evidence](release/platform-release-evidence.md).
