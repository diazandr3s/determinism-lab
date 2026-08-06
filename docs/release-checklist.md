# Field-wide release checklist

Record the completed, device-identifying attestation privately using
[platform-release-evidence.md](platform-release-evidence.md); never commit the filled template.
These are field-wide exit gates after the limited pilot, not prerequisites that must all be closed
before inviting pilot colleagues. Pilot entry and the evidence colleagues must return are defined
in [limited-field-pilot.md](limited-field-pilot.md).

- [ ] Controller CI passes on Windows, macOS, and Linux for Python 3.11 through 3.14.
- [ ] All dashboard Python/JavaScript tests run under one documented runner without import exits.
- [ ] Skill adapter, catalog, link/reference, wire, syntax, and offline-asset checks pass.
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
- [ ] Each available selected HSB/V4L2 source passes explicit physical-path validation using one
      single-process and one distributed baseline, at least three complete 2,000-sample repeats
      each, raw-summary recomputation, matching registered GDM expectation with fresh pre/post
      observations, and current immutable identities.
- [ ] HSB evidence records locked/bounded per-run PTP while source-timestamp → memory remains
      labeled experimental and sensor readout is compared; V4L2 source-side timing stays
      unavailable and Critical Host Path is compared.
- [ ] Requested/effective mismatch, invalid records, K1/K3 activation failure, and unlocked clocks
      fail visibly in negative tests.
- [ ] A clean Windows/macOS/Linux controller onboards a fresh target using only documented inputs.
- [ ] Native Windows runs the clean-room setup and a real-browser dashboard session; automated
      Python/Node CI is recorded separately and is not accepted as that evidence.
- [ ] A result-bundle v3 ZIP extracts into exactly one top-level directory, validates every
      checksum, preserves the dependency lock byte-for-byte, contains provenance/schema/raw
      evidence plus separate historical-row and current-readiness snapshots and active physical
      evidence with exact semantic bindings, and excludes addresses and SSH aliases; the client
      also verifies flat v1 and wrapped v2 compatibility fixtures, and the read-only tail report
      emits the outer ZIP SHA-256.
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
- [ ] Deployment/application identity changes and missing/tampered physical artifacts mark active
      physical validation stale; source/cabling changes clear active source readiness and require
      a new probe and validation.
- [ ] Cross-process per-device lease tests prove dashboard and standalone `labctl` operations
      conflict across registry paths and release after owner-process exit; the release operator
      also confirms no manual SSH or second-controller action overlaps benchmark capture.
- [ ] Ownership-marker tests prove owned workload cleanup, foreign/unmarked refusal, and the
      explicitly approved one-time legacy takeover path.
- [ ] Privileged clock/PTP/NIC failure-injection tests prove transactional rollback; successful
      changes are still reviewed and recorded as persistent device-owner changes.
- [ ] `CHANGELOG.md`, support matrix, third-party notices, and compatibility pins match the release.
- [ ] No registry, result, model, engine, credential, address, alias, or device serial is tracked.
- [ ] Release owner records the complete OS/firmware/driver/runtime baseline, hardware identity,
      target image digest, and test artifacts privately.
