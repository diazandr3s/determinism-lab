# Field-wide release checklist

Record the completed, device-identifying attestation privately using
[platform-release-evidence.md](platform-release-evidence.md); never commit the filled template.
These are field-wide exit gates after the limited pilot, not prerequisites that must all be closed
before inviting pilot colleagues. Pilot entry and the evidence colleagues must return are defined
in [limited-field-pilot.md](../limited-field-pilot.md).

- [ ] Controller CI passes on Windows, macOS, and Linux for Python 3.11 through 3.14.
- [ ] All dashboard Python/JavaScript tests run under one documented runner without import exits.
- [ ] Skill adapter, catalog, link/reference, wire, syntax, and offline-asset checks pass.
- [x] A clean-context agent given only the short “add my Holoscan app” prompt selected the
      instrumentation skill, passed controller checks, produced the bounded inventory and exact
      unconfirmed endpoint/clock/correlation/producer/outcome proposal, asked one grouped semantic
      confirmation, and stopped without editing or contacting a target.
- [x] The approved continuation is separately proven by validators, isolated-branch/worktree
      implementation, no-overwrite run config plus exact `config_sha256` from validated pre-patch
      bytes, and the real T7000 fixture route below. Every edited repository still requires its own
      branch/worktree; a different app's endpoint semantics always require its owner's confirmation.
- [ ] C++ `src/common/host_span.hpp` and Python `labctl.host_span` pass cross-language ABI,
      incomplete/truncated/CRC/duplicate/cardinality/outcome, single-producer, and no-overwrite
      tests; the finite runner binds plan/config/executable/device/artifact plus Git revision,
      verified-clean state (`source_dirty: false`), and bounded `source_state_sha256`, then
      atomically publishes the sidecar only after proving source state did not change.
- [ ] `labctl custom-app run` accepts only an already-built owner-owned executable inside a
      clean committed, non-symlink, non-group/world-writable Git workspace below target home;
      target Python 3.11–3.14/Git, matching fixed-runner deployment, typed argv, config digest,
      dry-run request digest, same-controller lease, and target flock all fail closed. Phase-1
      execution accepts synthetic only; physical custom launch is deferred until a reviewed
      source-open-receipt adapter exists, while reference applications retain HSB/V4L2 support.
- [ ] Every custom catalog application declares `runtime_kind`; managed-container previews bind
      current readiness's exact immutable image ID, while native runs bind no runtime image.
- [ ] The approval preview exposes full argv plus target/device, deployment, clean app Git state,
      executable, config, plan, source, and runtime-image identities. Its digest can confirm an
      apply only while every bound input and inspected target state is unchanged; changed state
      requires a new preview and approval.
- [ ] Custom documentation and tests prove no generic app upload/build/shell exists and that an
      owner binary/wrapper owns application/container startup, waiting, failure propagation,
      descendant cleanup, and timeout cleanup. Release operation externally reserves the device
      because another controller/account or manual command can bypass the local lease/flock scope.
- [ ] The `host-span-artifact` adapter accepts only a finalized, bounded `.hspan` + `.json` pair
      whose application/source/ordered metric/wire/host-clock/device bindings match the active
      catalog; browser and crafted-API tests prove dynamic metrics render while Run, Stop, and
      benchmark registration are inert and rejected by the backend.
- [ ] Catalog-change qualification restarts the dashboard, hard-reloads the browser, verifies the
      exact application ID from `/api/catalog`, and proves the observer displays only the newest
      finalized reference/custom artifact for each device.
- [ ] Release material labels custom applications observe only and experimental. Benchmark queue,
      source-readiness promotion, and result-bundle export are explicitly unsupported until a
      separately reviewed launchable adapter and export integration pass their own lifecycle,
      ownership, schema, compatibility, negative, and browser gates.
- [ ] Custom pilot handoff through the approved channel contains the owner-reviewed app commit and
      catalog commit/diff, approved plan, `config_sha256`, and response-verified artifact/sidecar
      SHA-256 values. Network/hardware identifiers are redacted; the logical lab device UUID
      remains as required provenance.
- [x] **Limited-pilot release-owner route, candidate `4b109e7`:** T7000 prepared the checked-in
      `host-span-holoscan-example` plan, used an owner-managed clean Git checkout and
      `examples/host-span-holoscan-python/run-in-container.sh`, completed exact-preview/apply with
      `runtime_kind: "managed-hololink-container"` and the readiness image ID, and published a
      final 300-record artifact with zero invalid/dropped records plus response-verified hashes.
      Dashboard restart exposed the exact catalog application and SSE collector metric; timeout
      cleanup left no temporary config, runtime directory, or container. Automated browser
      contracts passed, while an actual native graphical browser confirmation remains with the
      deferred Windows/pilot-browser gate below. This is a route diagnostic, not a performance
      benchmark or cross-device baseline.
- [ ] Linux static contracts pass: `bash -n scripts/*.sh`,
      `<python> scripts/test_native_contracts.py`, and
      `<python> scripts/test_engine_contracts.py` (`<python>` follows the repository platform
      convention).
- [ ] Both C++ applications actually build in the pinned CUDA/Holoscan target image for every
      supported capability configuration; host-runnable static contracts are not build evidence.
- [ ] Each qualified platform passes synthetic smoke in both topologies.
- [ ] Synthetic smoke requests DA3-BASE load and proves exact critical-frame count, bounded valid
      AI activation/drop evidence, plus current deployment, image, binary, engine, device, and
      application identities in both topologies.
- [ ] Each HSB/V4L2 source claimed as current passes explicit physical-path validation using one
      single-process and one distributed baseline, at least three complete 2,000-sample repeats
      each, raw-summary recomputation, matching registered GDM expectation with fresh pre/post
      observations, and current immutable identities.
      T7000 V4L2 passed this gate for the limited pilot at candidate `4b109e7`: all six rows were
      comparison-grade with zero invalid, aborted, or deadline-miss rows, and result-bundle v4
      verification passed. Other platform/source claims remain open.
- [ ] HSB evidence records locked/bounded per-run PTP while source-timestamp → memory remains
      labeled experimental and sensor readout is compared; V4L2 source-side timing stays
      unavailable and Critical Host Path is compared.
- [ ] Requested/effective mismatch, invalid records, K1/K3 activation failure, and unlocked clocks
      fail visibly in negative tests.
- [ ] A clean Windows/macOS/Linux controller onboards a fresh target using only documented inputs.
- [ ] **Deferred to a pilot colleague:** native Windows runs the clean-room setup and a real-browser
      dashboard session; automated Python/Node CI is recorded separately and is not accepted as
      that evidence.
- [ ] A result-bundle v4 ZIP extracts into exactly one top-level directory, validates every
      checksum, preserves the dependency lock byte-for-byte, contains provenance/schema/raw
      evidence plus separate historical-row and current-readiness snapshots and all active
      source-specific physical artifacts with exact semantic bindings, and excludes addresses and
      SSH aliases; the client
      also verifies flat v1 and wrapped v2/v3 compatibility fixtures, and the read-only tail
      report emits the outer ZIP SHA-256.
- [ ] Determinism comparison points use at least three repeats, default 2,000-sample fixed-N
      capture, and one changed independent variable; reduced sample demos are labeled exploratory.
- [ ] Applied benchmark runs document asynchronous acceptance; `benchmark status` and
      `benchmark wait` expose a bounded typed loopback snapshot, enforce host/timeout/poll bounds,
      make no target call, and return nonzero for timeout, driver failure, or stoppage.
- [ ] No standalone deploy/build/smoke command left registered readiness pointing to a stale
      downstream identity.
- [ ] Each physical launch recomputes a privacy-safe HSB bridge/camera-port or V4L2 endpoint
      fingerprint before any service mutation, binds it into the sidecar/row/readiness/evidence
      chain, detects a replacement at the same IP or node, and treats serial-less USB identity as
      explicitly port-bound rather than unique hardware identity.
- [ ] Deployment/application identity changes and missing/tampered physical artifacts stale every
      affected physical validation; changing one source/cable/mode stales that source without
      discarding independently current evidence for another source.
- [ ] Cross-process per-device lease tests prove dashboard and standalone `labctl` operations
      conflict across registry paths and release after owner-process exit; the release operator
      also confirms no manual SSH or second-controller action overlaps benchmark capture.
- [ ] Ownership-marker tests prove owned workload cleanup, foreign/unmarked refusal, and the
      explicitly approved one-time legacy takeover path.
- [ ] Target-root tests prove missing/managed roots are safe, symlink/non-directory roots fail,
      and an unmarked existing `~/determinism-lab` requires separate owner-reviewed takeover.
- [ ] Privileged clock/PTP/NIC failure-injection tests prove transactional rollback; successful
      changes are still reviewed and recorded as persistent device-owner changes.
- [ ] `CHANGELOG.md`, support matrix, third-party notices, and compatibility pins match the release.
- [ ] No registry, result, model, engine, credential, address, alias, or device serial is tracked.
- [ ] Release owner records the complete OS/firmware/driver/runtime baseline, hardware identity,
      target image digest, and test artifacts privately.
