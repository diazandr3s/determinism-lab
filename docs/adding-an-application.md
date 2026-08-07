# Add a Holoscan application

Phase 1 lets a colleague instrument an existing C++ or Python Holoscan application and display its
finalized measurements in the Determinism Lab dashboard. Start with a short prompt:

```text
Add my Holoscan app at "<path>". Inspect it and propose useful latency spans.
Do not change code until I approve the endpoints.
```

After reviewing the proposal:

```text
I approve those endpoints. Use a separate branch and worktree for every repository
you edit, instrument the app, and show its finalized measurements in the dashboard.
```

The `determinism-lab-instrument-app` skill discovers build and graph facts itself. The owner needs
to supply the path, confirm the proposed endpoint meaning, and approve only the mutations the
agent reaches.

## Current boundary

Phase 1 deliberately supports only:

- one process on one measured host;
- one host-monotonic clock for both endpoints;
- a stable sample ID across every measured handoff;
- one producer thread writing bounded records;
- finite runs with exactly one valid, invalid, or dropped outcome per sample/span; and
- synthetic input through the typed custom-run path.

Use `src/common/host_span.hpp` for C++ or `labctl.host_span` for Python. Both implement
`determinism-lab/host-span/v1`; an application-specific record format is not supported.

CUDA-event/kernel timing, distributed spans, cross-host or mixed-clock subtraction, an unkeyed
asynchronous handoff, multiple recorder producers, and physical custom-app launch need a new
reviewed contract. HSB/V4L2 remain supported by the reference applications. A custom physical
adapter must first prove a source-open receipt that binds the application to the exact opened
device/mode. An existing explicit synchronization point may define a host-visible endpoint, but an
agent must never add a synchronization merely to manufacture one.

## What the dashboard supports

The current `host-span-artifact` adapter is **observe only**. A typed controller command can run one
already-built, owner-approved finite executable with synthetic input from a constrained, clean Git
workspace on a registered target. When the resulting finalized `.hspan` file and same-name `.json`
sidecar become the newest run for that device, the dashboard verifies and displays the catalogued
metrics dynamically.

`labctl deploy` supplies the fixed lab runner, Python package, and catalog; it does not upload or
build the colleague's application. There is no generic upload, remote build, arbitrary shell, or
dashboard launch path. Dashboard Run/Stop, benchmark registration/queueing, physical-source
readiness promotion, and result-bundle export remain unsupported. The browser keeps those actions
inert, and the backend refuses lifecycle and benchmark requests. Each needs a separately reviewed
launchable adapter plus collector, benchmark, export, and browser coverage.

## Why the owner reviews endpoints

For every span, the owner and agent must agree on:

- the exact start and end operator, port, event, and source anchor;
- included queueing, copies, conversion, scheduling, synchronization, and GPU work;
- sample correlation through fan-out, retry, rejection, and drop paths;
- the one recorder-owning thread; and
- whether the end is a host event, GPU enqueue, or host-visible result after an existing wait.

A validator proves plan shape and source identity, not semantic meaning. New metrics remain
experimental: the artifact sidecar cannot promote itself above that ceiling.

## Agent call sequence

1. Inventory the trusted application workspace without executing application content.
2. Read the graph, build target, existing timing, process/thread boundaries, and completion path.
3. Present an unconfirmed, experimental instrumentation plan with exact source anchors and stable
   span/wire IDs.
4. Obtain the owner's explicit semantic confirmation and implementation authority.
5. Create a separate branch and worktree for every repository that will be edited; if application
   and catalog changes live in different repositories, isolate both. Preserve any user changes.
6. Validate the approved plan and prepare a no-overwrite run configuration **before patching**;
   retain the exact `config_sha256` printed by `prepare`.
7. Instrument the approved endpoints with the shared host-span runtime and build in the
   application's pinned environment.
8. Add globally unique metric/application catalog entries, regenerate/test the browser catalog,
   restart the dashboard, hard-reload the browser, and verify the exact application ID.
9. Confirm the device owner has already built and committed the instrumented app in an eligible,
   clean Git workspace on the target; the skill does not generically transfer or build it.
10. Check custom-only target Python/Git prerequisites, deploy the matching fixed lab runner/catalog,
    and use the phase-1 synthetic source. Physical custom launch waits for a reviewed source-open
    receipt adapter; use the reference applications to qualify HSB/V4L2.
11. Dry-run `labctl custom-app run`; review full argv plus target/device, deployment, application
    Git, executable, config, plan, source, and runtime-image identities. Approve its digest and
    apply while the device is externally reserved. The digest remains reusable only while all
    bound inputs and inspected target state remain unchanged.
12. Verify exact cardinality, ordering, outcomes, config/source/executable identities, and clean
    exit; then confirm the newest finalized artifact renders with lifecycle controls disabled.
13. Run enabled/disabled A/B trials when an owner-defined overhead threshold is available, then
    report each passed and untested gate separately.

Ambiguous semantics end in a proposal and focused questions, never a speculative patch.

## Manual procedure

Use a Python 3.11–3.14 interpreter for `<python>`. Paths may be absolute, but the plan's
application root and source paths are relative to one explicit trusted workspace.

### 1. Inventory, approve, and freeze the plan

```text
<python> agent/skills/determinism-lab-instrument-app/scripts/inventory.py --workspace "<workspace>" --root "<application-relative-path>"
<python> agent/skills/determinism-lab-instrument-app/scripts/validate_plan.py --workspace "<workspace>" "<plan-path>"
<python> scripts/run_instrumented_app.py prepare --workspace "<workspace>" --plan "<plan-path>" --output "<new-run-config-path>"
```

The plan must follow the skill's
[`plan-contract.md`](../agent/skills/determinism-lab-instrument-app/references/plan-contract.md).
`prepare` is the last pre-patch gate: it validates the reviewed source hashes, creates a new file
without overwrite, and binds the application ID, spans, wire IDs, producer, A/B control, and plan
digest. It prints `config_sha256`; retain that value with both files and supply it unchanged to
every dry-run/apply. Do not regenerate the run configuration from post-patch source.

### 2. Instrument and build

Wire the Determinism Lab runtime into the application's normal build/import path:

- C++: include `src/common/host_span.hpp` as `host_span.hpp` and use
  `determinism_lab::host_span::Recorder` plus `monotonic_now_ns()`. For a separate repository,
  add the exact reviewed Determinism Lab checkout as a pinned, read-only include dependency; do
  not retype or modify the ABI header. Record its commit and header SHA-256 in the handoff.
- Python: import `Recorder`, `Reason`, and `monotonic_now_ns` from `labctl.host_span`. A native
  owner wrapper must add the deployed `$HOME/determinism-lab` root to `PYTHONPATH`; a managed
  container wrapper must mount the deployed `labctl` package read-only and set its container
  `PYTHONPATH`, as the checked-in example does. Do not install an unpinned replacement package.

At finite-run startup, read these runner-provided values rather than hard-coding paths or IDs:

- `DETERMINISM_LAB_HOST_SPAN_PATH`
- `DETERMINISM_LAB_HOST_SPAN_MAX_RECORDS`
- `DETERMINISM_LAB_HOST_SPAN_IDS`
- `DETERMINISM_LAB_EXPECTED_SAMPLES`
- `DETERMINISM_LAB_SAMPLE_START`
- `DETERMINISM_LAB_RUN_ID`
- `DETERMINISM_LAB_EFFECTIVE_SOURCE`
- `DETERMINISM_LAB_SOURCE_BINDING_SHA256`
- `DETERMINISM_LAB_APPROVAL_REQUEST_SHA256`
- `DETERMINISM_LAB_RUNTIME_IMAGE_ID` for `managed-hololink-container`

Create one recorder on the approved producer thread. For every expected sample and declared span,
write exactly one `record`, `record_invalid`, or `record_dropped` outcome. Finalize the recorder
before returning success. A crash, missing finalize, truncation, duplicate outcome, wrong wire ID,
or incomplete sample range fails closed.

Keep an instrumentation control in the application. The typed custom runner sets
`DETERMINISM_LAB_INSTRUMENTATION=1`; the application's normal owner-controlled launcher must be
able to omit it or set it to `0` for an instrumentation-disabled overhead A/B. A disabled launch
does not publish a host-span artifact and therefore is not a custom-run dashboard result.

### 3. Add the observe-only catalog entries

Add one host-clock span metric per approved plan span to `catalog/catalog.json`. Metric IDs,
wire IDs, `state_field`, and `ui_key` are global catalog identifiers: allocate values that do not
collide with any existing entry. Each metric needs the same `id` and `wire_id` as the plan,
`unit: "ns"`, `clock_domain: "host"`, display metadata, aggregations, and an experimental
qualification policy.

Add an application whose ordered `metric_ids` exactly match the plan:

```json
{
  "id": "my-app",
  "label": "My App",
  "topology": "single-process",
  "runner_adapter": "host-span-artifact",
  "runtime_kind": "native",
  "binary": "my_app",
  "roles": ["measurement"],
  "source_ids": ["synthetic"],
  "workload_ids": ["off"],
  "metric_ids": ["my-approved-host-span"],
  "required_capabilities": ["nvidia-gpu", "holoscan-sdk"],
  "smoke_scenarios": ["finite-host-span"]
}
```

The application ID must match the plan/run manifest. Phase 1 declares only `synthetic`; adding a
physical source to the catalog does not bypass the typed runner's source-open-receipt gate. Every
application must declare `runtime_kind`: use `native` for direct execution or
`managed-hololink-container` only for a wrapper that consumes the exact immutable image ID from
current readiness.
Regenerate and validate the browser snapshot:

```text
<python> tools/catalog_codegen.py
<python> tools/catalog_codegen.py --check
<python> dashboard/tests/test_host_span_ingest.py
node dashboard/tests/test_experiments_ui.js
```

Node 22 is a developer/release-test prerequisite for the JavaScript command, not a dashboard
runtime dependency. Stop the existing foreground dashboard, start it again with
`<python> -m labctl dashboard`, hard-reload the browser, and verify the exact new application ID in
`/api/catalog`. The server caches the catalog and adapters for its process lifetime.

The collector binds application ID, device UUID, host ID, source, ordered metric IDs, wire IDs,
host clock, artifact hash, exact outcomes, and the catalog currently served to the browser. It
never creates an ad-hoc metric from artifact data.

### 4. Run the already-built target application

The device owner must place and build the instrumented application before the agent reaches this
step. Its workspace must be a non-symlink, clean Git checkout at a commit, below the target user's
home, owned by that user, and not group/world writable. Tracked or non-ignored untracked changes
are rejected. `--remote-workspace` is a normalized path relative to home such as `apps/my-app`,
never `~/apps/my-app` or an absolute path. The executable binary or wrapper must be an owner-owned,
non-symlink, non-group/world-writable executable inside that workspace.

This is a cooperative-owner, observe-only boundary, not a sandbox for hostile application code.
The source-state digest covers tracked and non-ignored untracked workspace bytes; Git-ignored
build trees, native shared libraries, external data/models, and other runtime dependencies are not
implicitly captured. The executable bytes are bound separately, and a managed-container run also
binds its immutable image ID. Record any remaining dependencies in the owner-reviewed handoff.
The target owner can still race their own files after inspection, so reserve the device and do not
edit, build, install dependencies, or run another controller during the closed request.

For Python or containerized applications, use an executable owner-controlled wrapper inside the
workspace. It must start the app/container, wait for the complete finite run, propagate failure,
and stop/reap all descendants on success, error, signal, or timeout. The Linux lab runner bounds
output and terminates the child process group on timeout, but cannot own detached processes or
arbitrary container lifecycle.
Controller arguments remain a bounded typed argv and are never evaluated as a shell command.
For clarity, the controller caps custom SSH stdout and stderr independently, and the provenance
reader caps each Git stdout/stderr stream independently; application stdout and stderr retain
separate bounded tails.

Run the target doctor and ensure the custom-only prerequisite block reports target Python
3.11–3.14 and Git ready. Deploy this controller checkout after the catalog change; deployment
contains `labctl`, `labctl.host_span`, the fixed runner, and catalog, but never the user app:

```text
<python> -m labctl --json doctor target <host>
<python> -m labctl --json deploy <host>
<python> -m labctl --json deploy <host> --apply
```

Phase-1 typed custom execution is synthetic-only. Physical custom execution is deferred until a
reviewed adapter can issue and validate a source-open receipt; a recorded probe alone is not such a
receipt. Reference applications continue to support and qualify HSB/V4L2.

Preview one closed request. Review its full typed arguments and target/device,
deployment/config/plan, clean Git/source-state, executable, source, sample range, timeout, runtime
kind, and immutable runtime-image identities. The printed request digest can confirm a later apply
only while every bound input and inspected target state remains unchanged. If anything changes,
preview again and approve the new digest:

```text
<python> -m labctl --json custom-app run <host> --config "<run-config-path>" --config-sha256 <config-sha256> --remote-workspace apps/my-app --executable build/my-app --source synthetic --samples <count> -- <typed-application-arguments>
<python> -m labctl --json custom-app run <host> --config "<run-config-path>" --config-sha256 <config-sha256> --remote-workspace apps/my-app --executable build/my-app --source synthetic --samples <count> --approve-request-sha256 <request-sha256> --apply -- <typed-application-arguments>
```

The controller holds a `DeviceOperationLease` shared with its dashboard and other `labctl`
operations; the remote command also holds the target's lab flock. These locks do not guarantee
exclusion of another controller/account or manual command, so externally reserve the device and
stop other workloads for the complete run. The command transfers only the exact config bytes,
stops lab-owned reference workloads, and invokes the fixed target runner. It never uploads/builds
the app or executes caller-provided shell text.

The sidecar records the Git `source_revision`, `source_dirty: false`, and `source_state_sha256` over
the bounded tracked workspace state. The runner rejects dirty workspaces and rehashes before atomic
sidecar publication, so any source change fails closed. A successful apply response returns the
verified `artifact_sha256` and `sidecar_sha256`. Successful structure remains `experimental`;
invalid/drop/cardinality failures are `invalid`.

The observer considers only the newest finalized reference or custom artifact for each registered
device. A newer run replaces the displayed custom result; it is not a run history or app launcher.
Custom `.hspan` pairs are excluded from standard result-bundle export.

## Known-good real Holoscan diagnostic

`examples/host-span-holoscan-python/` is a finite two-operator Python Holoscan graph registered as
`host-span-holoscan-example` with metric `example_source_to_sink`. It is the release diagnostic for
the real Holoscan custom path, not a latency or determinism performance benchmark. Its checked-in
plan describes the already-reviewed instrumentation, and `run-in-container.sh` is the owner
wrapper. Its catalog entry explicitly declares `runtime_kind: "managed-hololink-container"`; the
custom request and wrapper use the exact immutable image ID from current target readiness, never a
mutable tag.

Prepare a fresh config from the checked-in plan and retain the printed digest:

```text
<python> scripts/run_instrumented_app.py prepare --workspace "." --plan "examples/host-span-holoscan-python/instrumentation-plan.json" --output "<new-run-config-path>"
```

The device owner prepares a Git checkout of this release below target home—for example
`~/apps/determinism-lab`—and ensures the wrapper is executable and the pinned image is present.
This is the owner-managed target workspace; the agent does not copy or build it. After target
doctor, matching lab deployment, and dashboard restart/hard reload, preview and apply:

```text
<python> -m labctl --json custom-app run <host> --config "<new-run-config-path>" --config-sha256 <config-sha256> --remote-workspace apps/determinism-lab --executable examples/host-span-holoscan-python/run-in-container.sh --source synthetic --samples 100 -- --work-iterations 1000
<python> -m labctl --json custom-app run <host> --config "<new-run-config-path>" --config-sha256 <config-sha256> --remote-workspace apps/determinism-lab --executable examples/host-span-holoscan-python/run-in-container.sh --source synthetic --samples 100 --approve-request-sha256 <request-sha256> --apply -- --work-iterations 1000
```

Pass this diagnostic only when the exact application ID appears in `/api/catalog`, the applied run
publishes a verified pair, and the newest-only observer renders `example_source_to_sink` while all
custom lifecycle/benchmark controls stay inert. Report its measured duration only as experimental
fixture output; do not compare it across devices or releases as a benchmark.

## Acceptance checklist

A phase-1 observe-only integration is ready for the limited pilot only when:

- the owner-confirmed plan, no-overwrite pre-patch config, and exact `config_sha256` are retained;
- the patch is isolated and uses one shared recorder implementation without added synchronization;
- the owner-built target workspace/executable meet the clean-commit, ownership, mode, Git, and
  wrapper-lifecycle contract, and the typed run uses synthetic input;
- every finite run has exact per-sample/per-span outcomes and a verified adjacent sidecar;
- the sidecar binds the exact config, executable, clean source revision (`source_dirty: false`),
  `source_state_sha256`, runtime kind, and any required immutable image identity;
- an enabled/disabled control exists and unqualified overhead is reported honestly;
- catalog metrics exactly match manifest span and wire IDs and remain experimental;
- a restarted dashboard exposes the application ID and renders the newest finalized metrics while
  keeping Run/Stop/benchmark actions inert;
- malformed, partial, wrong-device, wrong-source, and catalog-mismatch evidence fails closed; and
- the approved-channel handoff retains the app commit, catalog commit/diff, approved plan, config
  digest, and response-verified artifact/sidecar hashes, and names physical custom launch,
  benchmark, and export gates that were not tested or are unsupported.

The [architecture](architecture.md), [agent workflow](agent-workflows.md), and
[limited pilot guide](limited-field-pilot.md) define the adjacent controller and rollout boundary.
