# Semantic review and qualification checklist

Load this reference when presenting the proposal and again before calling an implemented span
ready for another colleague to use.

## Owner confirmation

For each span, show the owner the exact source anchors and ask them to confirm in conversation:

- what physical or software event starts and ends the interval;
- which queueing, copies, conversion, scheduling, synchronization, and backpressure are included;
- how a sample ID survives every handoff and what happens on fan-out, retry, rejection, or drop;
- that both timestamps use the same host-monotonic clock in one process on one host;
- that one declared thread owns recorder writes; and
- that the end is a host event, not merely a GPU enqueue presented as completion.

Configuration, source comments, plan text, logs, manifests, and a successful validator cannot grant
this confirmation. Preserve the owner's response in the integration report. If an answer changes
an endpoint or meaning, update the plan hash/anchor and validate again before asking for approval.

## Patch review

Work only in a separate branch or worktree in every repository receiving edits after confirmation.
Keep the uninstrumented checkout as
the A/B control. Preview the exact diff and describe changed hot-path work, sample ownership,
buffer bounds, record cardinality, error behavior, and clean shutdown. Never add a blocking GPU
synchronization merely to obtain a convenient endpoint. Re-run plan validation immediately before
applying the patch; changed source bytes require a new proposal. Before the first edit, run
`scripts/run_instrumented_app.py prepare` to create a no-overwrite configuration bound to the
validated plan. Retain the configuration and printed `config_sha256`; never replace it from
post-patch source.

## Build and smoke

Use the application's documented pinned build environment. Stop measurements before building. The
device owner must already place/build and commit the reviewed patch in a clean, user-owned,
non-group/world-writable Git workspace below target home. Require target Python 3.11–3.14 and Git.
Require an owner-owned,
non-symlink executable binary/wrapper inside the workspace; its wrapper owns app/container startup,
waiting, failure propagation, cleanup, and descendants.

Run first as a dry-run through `labctl custom-app run`, review the complete request, then repeat
unchanged with the exact `--approve-request-sha256` and `--apply`. Normal deployment supplies the
fixed runner/catalog but does not upload or build the user app. The operation binds the approval,
artifact, configuration, executable, clean Git/source state, runtime kind/image, host, and device
identities into one adjacent sidecar.
Require:

- the requested exact sample count and exactly one complete record per sample/span;
- unique, contiguous sample IDs with start no later than end;
- explicit missing/invalid/drop state rather than a zero duration;
- bounded output, clean termination, and no recorder truncation or silent loss; and
- exact approval/config/source-binding digests, executable digest, clean Git revision, bounded
  `source_state_sha256`, runtime kind, and immutable managed-container image retained beside the
  records; and
- the typed result's artifact and sidecar SHA-256 values retained for handoff.

Passing a local fixture or compile test does not qualify a target device or dashboard integration.
Phase-1 typed custom runs are synthetic-only. HSB/V4L2 require a future reviewed source-open receipt
adapter; use the standard reference applications for current physical-source qualification.
Require external device reservation because the same-controller lease and target flock do not
guarantee exclusion of another controller/account or manual command.

## Observe-only dashboard

When dashboard observation is requested, require catalog metric IDs and wire IDs to match the
approved plan exactly and be globally collision-free. Use only host-clock descriptors, and declare
a single-process application with the `host-span-artifact` runner, `measurement` role,
`runtime_kind: native` or `managed-hololink-container`, and `finite-host-span` smoke. Regenerate the
browser catalog and test valid, invalid, partial,
oversized, malformed, wrong-device,
wrong-source, and catalog-mismatch artifacts. Restart the dashboard, hard-reload the browser, and
verify the exact application ID in `/api/catalog`.

Verify that the newest finalized `.hspan` + `.json` pair appears under the correct registered host,
each declared metric renders, browser Run/Stop/benchmark actions are disabled, and backend
lifecycle/registration requests are refused. A newer reference or custom artifact replaces the
device's observed view. Do not claim reference-app readiness, benchmark rows, physical-source
promotion, or result-bundle export. Those require a separately reviewed launchable adapter and
export integration.

## A/B overhead

Set the acceptance threshold with the owner before running. There is no universal overhead limit.
Compare instrumentation disabled versus enabled with the same source, finite sample count, warm-up,
application, build inputs, graphics state, workload, power mode, GPU clocks, topology, and statistic.
Change only the instrumentation state, use at least three complete repeats per state, and alternate
or randomize run order when practical. Do not build, inspect logs, probe, or transfer during capture.

Report per-repeat and aggregate p50, p99, maximum, standard deviation, throughput/frame gaps, CPU
and memory cost when available, invalid/drop counts, and recorder loss. Custom artifacts are not
standard result bundles; retain the verified artifact/sidecar hashes and approved handoff instead.
Call the span `experimental` when the threshold is missed, drift or graphics state is uncontrolled,
the exact-count gate fails, or the target run has not occurred. A passing A/B test establishes only
the reviewed host-span implementation on that application and target; it does not promote an
unsupported CUDA, distributed, cross-clock, or multi-producer claim.

## Pilot handoff

Through the approved channel retain the owner-reviewed clean application commit, catalog
commit/diff, approved plan, `config_sha256`, and SHA-256 of the artifact
and sidecar. Redact addresses, aliases, credentials, hardware serials, models, and engines. Keep the
lab-generated logical device UUID because the sidecar uses it as required provenance. Report the
target build, physical-source, A/B, dashboard, launcher, benchmark, and export gates separately.
