# Holoscan Determinism Lab

Determinism Lab measures latency distributions and run-to-run determinism for Holoscan
applications on NVIDIA devices. A browser dashboard runs on a Windows, macOS, or Linux controller,
operates NVIDIA Linux targets through key-based OpenSSH, and exports verified result bundles.

This repository is an authenticated internal limited-field pilot. It is not yet a field-wide
hardware qualification. See the [support matrix](docs/support-matrix.md) and
[pilot boundary](docs/limited-field-pilot.md).

## System boundary

- **Controller:** Python 3.11–3.14, Git, OpenSSH, and a current browser. CUDA and Docker are not
  required. The dashboard is a loopback-only, standard-library Python service with vendored assets.
- **Measured target:** an NVIDIA Linux/Holoscan system with key-based SSH, Docker, the NVIDIA
  container runtime, systemd, and sufficient storage. Windows and macOS are controllers only.
- **Inputs:** Holoscan Sensor Bridge (HSB), USB/V4L2 camera, or synthetic frames.
- **Applications:** the reference single-process and distributed UCXX applications, plus
  owner-reviewed custom applications that publish finite synthetic-input host-span artifacts for
  observation. Phase-1 typed custom runs do not open HSB or V4L2 devices.
- **Evidence:** reference benchmarks export fixed-sample records and provenance in a verified ZIP.
  Phase-1 custom applications publish a verified `.hspan` + `.json` pair; those artifacts are not
  yet part of benchmark registration or result-bundle export.

Target drivers, Docker, NVIDIA Container Toolkit, firmware, OS packages, and network interfaces
remain device-owner prerequisites. Determinism Lab checks selected prerequisites and reports the
rest; it does not install or alter them without explicit authority. See
[target prerequisites](docs/target-prerequisites.md).

## Agent-assisted setup

Repository-aware agents start from [AGENTS.md](AGENTS.md) and the canonical skills in
`agent/skills/`. Skills discover local facts, preview mutations, and ask focused questions only
when identity or approval cannot be determined safely.

### 1. Prepare the controller

```text
Set up this computer as a Determinism Lab controller using the repository skills.
Inspect first, show previews, and ask me only when an approval is required.
```

### 2. Add a measured device

An OpenSSH alias is preferred, but `user@IP` is accepted.

```text
Onboard my T7000 at SSH target field@192.0.2.20 as "Demo T7000".
Use V4L2 as the intended source. Inspect it first and ask for any approval you need.
```

For an unfamiliar NVIDIA x86 target:

```text
Assess and onboard the NVIDIA x86 Linux target field@192.0.2.20 as "Lab x86".
Detect what you can. If no reviewed profile matches, stop and ask the platform owner
for reviewed build values; do not infer them. Keep it experimental unless this exact
platform can be qualified.
```

That prompt routes an unfamiliar family through `determinism-lab-platform-profile`, which prepares
the bounded owner-review questions and then returns to onboarding with explicit values. Users do
not need to know the profile fields in advance.

### 3. Qualify and benchmark a physical source

```text
Qualify V4L2 on "Demo T7000" with the standard 3x2000 single-process and
distributed baselines. Preserve and restore graphics state, then export and verify
the result bundle.
```

### 4. Integrate another Holoscan application

```text
Add my Holoscan app at "<path>". Inspect it and propose useful latency spans.
Do not change code until I approve the endpoints.
```

After reviewing the proposal, a typical follow-up is:

```text
I approve those endpoints. Use a separate branch and worktree for every repository
you edit, instrument the app, and show its finalized measurements in the dashboard.
```

The `determinism-lab-instrument-app` skill inventories and plans first, prepares a no-overwrite run
configuration with an exact digest, then guides the reviewed patch, finite target run, and
observe-only dashboard adapter. Phase-1 typed custom execution is synthetic-only; physical custom
launch is deferred until a reviewed adapter can prove source-open receipts.
The owner must confirm each endpoint; an agent must not invent timing semantics or add
synchronization. Dashboard Run/Stop, benchmark registration, and bundle export require a
separately reviewed launchable adapter and are not part of this phase. See
[adding an application](docs/adding-an-application.md).

### 5. Diagnose a failure

```text
Diagnose the failed onboarding step on "Demo T7000" using the repository skill.
Preserve the first failure and do not delete caches or make changes without a preview.
```

## Manual setup

Use Python 3.11–3.14. On Windows choose an explicit launcher such as `py -3.14` (falling back
through `-3.13`, `-3.12`, and `-3.11`); do not use ambiguous `py -3`. On macOS/Linux, `<python>`
means a `python3` whose version is `>=3.11,<3.15`.

Clone through the authenticated internal URL supplied by the project owner, then inspect before
repairing anything:

```text
git clone <authenticated-internal-repository-url> determinism-lab
cd determinism-lab
git status --short --branch
git submodule status --recursive
<python> -m labctl --json doctor controller
```

If doctor reports missing submodule or Git LFS data, obtain checkout/network approval before:

```text
git submodule update --init --recursive
git -C external/hololink lfs pull
```

Start the dashboard in a dedicated foreground terminal and leave it supervised:

```text
<python> -m labctl dashboard
```

Open the printed `127.0.0.1` URL only after `/api/catalog` responds. Stop with Ctrl-C at handoff.
See [controller setup](docs/controller-setup.md) for Windows, macOS, Linux, SSH, and retry details.

In another terminal, run the target doctor, then use combined onboarding. An unregistered target
is inspected before the first registry mutation; `--name` supplies the display name if preflight
passes:

```text
<python> -m labctl --json doctor target <ssh-target>
<python> -m labctl --json onboard <ssh-target> --name "<display-name>" --source <source>
<python> -m labctl --json onboard <ssh-target> --name "<display-name>" --source <source> --apply --approve-sudo
```

Choose `auto`, `hsb`, `v4l2`, or `synthetic`; an explicit source fails closed. For a target already
in the registry, omit `--name`. `host add` remains available only when you deliberately want a
registry entry without onboarding. The apply example assumes the owner reviewed and approved the
managed clock-service change. Add `--allow-network` only if the preview says locked image/engine
inputs are not cached and the owner separately approves target downloads. Add image replacement,
legacy takeover, or other approval flags only when that exact preview and owner decision require
them.

T7000, T5000, and DGX Spark have reviewed profiles. If preflight cannot match one, stop before
onboarding and obtain platform-owner-reviewed build values for GPU mode/target, Hololink support,
and CUDA architecture. Do not copy or infer them from another x86 device. Only after the platform
owner supplies those exact values may an unknown platform preview unlocked, experimental
onboarding:

```text
<python> -m labctl --json onboard <ssh-target> --name "<display-name>" --source <source> --gpu-mode <igpu|dgpu> --gpu-target <label> --hololink <on|off> --cuda-arch <NNN>
<python> -m labctl --json onboard <ssh-target> --name "<display-name>" --source <source> --gpu-mode <igpu|dgpu> --gpu-target <label> --hololink <on|off> --cuda-arch <NNN> --apply --allow-unlocked
```

Omit `--name` only if the target is already registered, and add `--allow-network` only after the
separate download approval described above. Never copy those values. If preflight finds an
existing unmarked `~/determinism-lab`, review its
bounded inventory with the device owner. Only when that exact directory is confirmed as the lab's
managed root may the one-time apply add `--approve-target-root-takeover`. Image replacement,
legacy workload/clock-file takeover, and target downloads remain separate approvals.

Onboarding deploys a checksummed generation to `~/determinism-lab`, builds both reference apps and
DA3 engines, configures and verifies a reviewed clock profile or records an explicitly unlocked
experimental clock state, and records both-topology synthetic load smoke in readiness.

## Manual custom-application observation

Phase 1 supports one C++/Python process, same-host monotonic timestamps, stable sample IDs, and one
recorder producer. Before editing, inventory and validate the approved plan and create a new
no-overwrite config:

```text
<python> agent/skills/determinism-lab-instrument-app/scripts/inventory.py --workspace "<workspace>" --root "<application-relative-path>"
<python> agent/skills/determinism-lab-instrument-app/scripts/validate_plan.py --workspace "<workspace>" "<plan-path>"
<python> scripts/run_instrumented_app.py prepare --workspace "<workspace>" --plan "<plan-path>" --output "<new-run-config-path>"
```

Retain the printed `config_sha256`. Patch only the approved endpoints with
`src/common/host_span.hpp` or `labctl.host_span`; consume the `DETERMINISM_LAB_*` contract and emit
one valid, invalid, or dropped outcome per sample/span. Use a separate branch/worktree in every
repository edited; if the application and catalog are in different repositories, each gets its
own. Add globally unique host-clock metrics and a `host-span-artifact` application with an explicit
`runtime_kind` to `catalog/catalog.json`, then:

```text
<python> tools/catalog_codegen.py
<python> tools/catalog_codegen.py --check
```

Restart the dashboard, hard-reload the browser, and verify the ID in `/api/catalog`. The owner must
already have built and committed the app in a clean, user-owned, non-group/world-writable Git
workspace below target home. Its in-workspace executable/wrapper owns app/container lifecycle and
descendants. There is no generic app upload/build/shell path. Target Python 3.11–3.14 and Git are
custom-only prerequisites; deploy the matching fixed runner/catalog:

```text
<python> -m labctl --json doctor target <host>
<python> -m labctl --json deploy <host>
<python> -m labctl --json deploy <host> --apply
```

Phase-1 typed custom runs accept only `synthetic`. HSB/V4L2 remain available to the reference
applications; physical custom launch is deferred until a reviewed adapter emits and validates a
source-open receipt. For a managed Holoscan container, the catalog declares
`runtime_kind: "managed-hololink-container"` and the request binds the target readiness record's
exact immutable image ID.

Preview the closed request. It exposes the full typed argv and the bound target, device, deployment,
application Git state, executable, config, plan, source, and runtime-image identities. The printed
request digest remains a usable confirmation only while every bound input and inspected target
state is unchanged; a changed value requires a new preview and approval. Apply with that digest:

```text
<python> -m labctl --json custom-app run <host> --config "<run-config-path>" --config-sha256 <config-sha256> --remote-workspace apps/my-app --executable build/my-app --source synthetic --samples <count> -- <typed-application-arguments>
<python> -m labctl --json custom-app run <host> --config "<run-config-path>" --config-sha256 <config-sha256> --remote-workspace apps/my-app --executable build/my-app --source synthetic --samples <count> --approve-request-sha256 <request-sha256> --apply -- <typed-application-arguments>
```

Reserve the device externally: the controller lease and target flock cannot guarantee exclusion of
another controller/account or manual command. The sidecar binds config/executable plus the clean
Git revision (`source_dirty: false`) and bounded `source_state_sha256`; source changes fail closed.
The applied response returns verified `artifact_sha256` and `sidecar_sha256` values. The dashboard
shows only the device's newest finalized artifact, with no custom launch controls; custom artifacts
are excluded from result bundles. See
[adding an application](docs/adding-an-application.md) for wrapper, handoff, and qualification rules.
The real Holoscan fixture in `examples/host-span-holoscan-python/` diagnoses this path; its timing
is deliberately experimental and is not a performance benchmark.

## Manual physical-source benchmark

Keep the target reserved to this controller for the complete queue. Do not deploy, build, probe,
read target logs, or start another workload while capture is active.

Use the reviewed pair for the selected source:

- HSB: `configs/benchmark/physical-hsb-single.json` and `configs/benchmark/physical-hsb-distributed.json`
- V4L2: `configs/benchmark/physical-v4l2-single.json` and `configs/benchmark/physical-v4l2-distributed.json`

If V4L2 onboarding reports ambiguity, or before qualification, preview and record one exact mode.
Add `--video-device /dev/videoN` when more than one capture node is reported, then rerun onboarding:

```text
<python> -m labctl --json probe <host> --source v4l2 --video-format MJPG --video-width 1920 --video-height 1080 --video-fps 30
<python> -m labctl --json probe <host> --source v4l2 --video-format MJPG --video-width 1920 --video-height 1080 --video-fps 30 --record
<python> -m labctl --json probe <host> --source v4l2 --video-format MJPG --video-width 1920 --video-height 1080 --video-fps 30 --record --apply
```

Retain the initial host-scoped graphics observation, preview/apply the intended `--enable` or
`--disable` state, then confirm the resulting status is fresh. Restore the initial state after the
queue:

```text
<python> -m labctl --json benchmark status --host <host>
<python> -m labctl benchmark graphics <host> --disable
<python> -m labctl benchmark graphics <host> --disable --apply
<python> -m labctl --json benchmark status --host <host>
```

Register both configurations for at least three repeats and 2,000 samples. Each applied response
returns the exact positive `experiment.id` needed for validation:

```text
<python> -m labctl --json benchmark register <host> --config-file "<single-config>" --label physical-single --repeats 3 --samples 2000 --graphics-state <enabled|disabled>
<python> -m labctl --json benchmark register <host> --config-file "<single-config>" --label physical-single --repeats 3 --samples 2000 --graphics-state <enabled|disabled> --apply
<python> -m labctl --json benchmark register <host> --config-file "<distributed-config>" --label physical-distributed --repeats 3 --samples 2000 --graphics-state <enabled|disabled>
<python> -m labctl --json benchmark register <host> --config-file "<distributed-config>" --label physical-distributed --repeats 3 --samples 2000 --graphics-state <enabled|disabled> --apply
<python> -m labctl benchmark run --host <host>
<python> -m labctl benchmark run --host <host> --apply
<python> -m labctl --json benchmark wait --host <host> --timeout 3600 --poll 2
<python> -m labctl benchmark validate-source <host> --source <hsb|v4l2> --experiment-id <single-id> --experiment-id <distributed-id>
<python> -m labctl benchmark validate-source <host> --source <hsb|v4l2> --experiment-id <single-id> --experiment-id <distributed-id> --apply
<python> -m labctl benchmark export --host <host> --output "<bundle.zip>"
<python> scripts/bundle_tail_report.py "<bundle.zip>"
```

A successful wait means the queue stopped; source validation and row qualification must still
pass. Restore the retained initial graphics state after success, failure, or interruption. The
[benchmark request reference](docs/benchmark-request.md) documents every request field and the
physical baseline contract.

## Reading and sharing results

The primary comparison span is same-clock Critical Host Path (`t2 - t1`). HSB Sensor Readout
(`tm - t0`) is comparison-grade when valid, while HSB source-to-memory remains experimental and
V4L2 source-side timing is unavailable. Synthetic data measures a controlled compute path, not
physical sensor latency. Qualification is stored per metric; a valid row is not permission to
compare metrics with different endpoint semantics.

Use at least three repeats, compare the same statistic, and change one independent variable.
The standard 2,000-sample run supports p99; use verified raw records and at least 10,000 samples
for an observed p99.9 investigation. A standard bundle intentionally retains the lab-generated
logical device UUID for provenance. Share the verified ZIP only through an approved channel; never
share registry files, SSH configuration, credentials, network addresses, hardware serials, models,
or TensorRT engines.

## Documentation map

- [Agent lifecycle and prompts](docs/agent-workflows.md)
- [Controller setup](docs/controller-setup.md) and [target prerequisites](docs/target-prerequisites.md)
- [Benchmark request schema](docs/benchmark-request.md)
- [Application integration and instrumentation](docs/adding-an-application.md)
- [Architecture](docs/architecture.md) and [adding an input source](docs/adding-a-source.md)
- [Support and qualification matrix](docs/support-matrix.md)
- [Limited field pilot](docs/limited-field-pilot.md)
- [Maintainer release checklist](docs/release/release-checklist.md)

See [NOTICE.md](NOTICE.md), [SECURITY.md](SECURITY.md), [SUPPORT.md](SUPPORT.md), [OWNERSHIP.md](OWNERSHIP.md), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) before distribution.
