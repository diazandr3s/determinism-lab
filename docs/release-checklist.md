# Field release checklist

- [ ] Controller CI passes on Windows, macOS, and Linux for Python 3.11 through 3.14.
- [ ] All dashboard Python/JavaScript tests run under one documented runner without import exits.
- [ ] Skill adapter, catalog, link/reference, wire, syntax, and offline-asset checks pass.
- [ ] Linux static contracts pass: `bash -n scripts/*.sh`,
      `python scripts/test_native_contracts.py`, and
      `python scripts/test_engine_contracts.py`.
- [ ] Both C++ applications actually build in the pinned CUDA/Holoscan target image for every
      supported capability configuration; host-runnable static contracts are not build evidence.
- [ ] Each qualified platform passes synthetic smoke in both topologies.
- [ ] Synthetic smoke requests DA3-BASE load and proves exact critical-frame count, bounded valid
      AI activation/drop evidence, plus current deployment, image, binary, engine, device, and
      application identities in both topologies.
- [ ] Available physical HSB/V4L2 sources pass hardware smoke; HSB rows record PTP evidence, while
      source-timestamp → memory remains labeled experimental and sensor readout is compared.
- [ ] Requested/effective mismatch, invalid records, K1/K3 activation failure, and unlocked clocks
      fail visibly in negative tests.
- [ ] A clean Windows/macOS/Linux controller onboards a fresh target using only documented inputs.
- [ ] A result bundle validates checksums, contains provenance/schema/raw evidence, and excludes
      addresses and SSH aliases.
- [ ] Determinism comparison points use at least three repeats, default 2,000-sample fixed-N
      capture, and one changed independent variable; reduced sample demos are labeled exploratory.
- [ ] No standalone deploy/build/smoke command left registered readiness pointing to a stale
      downstream identity.
- [ ] The release operator confirms no standalone `labctl` process overlaps dashboard benchmark
      capture; shared per-device cross-process exclusion is not yet mechanical.
- [ ] `CHANGELOG.md`, support matrix, third-party notices, and compatibility pins match the release.
- [ ] No registry, result, model, engine, credential, address, alias, or device serial is tracked.
- [ ] Release owner records hardware model/UUIDs, target image digest, and test artifacts privately.
