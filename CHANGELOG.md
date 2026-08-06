# Changelog

All notable internal field releases are recorded here. Dates use ISO 8601.

## Unreleased

- Add bounded, read-only loopback benchmark status and finite `labctl benchmark wait` operations
  so agents can follow asynchronous queues without target probes, logs, SSE scraping, or raw reads.
- Treat the optional DMI product UUID as non-fatal when binding launches to target hardware, so
  Arm devices without that sysfs field reach the explicit fingerprint check under `pipefail`.
- Avoid awk's reserved `index` built-in name in the launch-time clock attestation filter.
- Disable systemd's argument-level environment expansion for distributed-role waiters so their
  loopback port variables reach the guarded shell instead of becoming empty strings.
- Replace the complete Hololink receiver timestamp pair at the repository-owned post-receiver t1
  boundary without weakening duplicate-key rejection for unrelated metadata.
- Preserve byte-exact dependency-lock provenance in exports and wrap result-bundle v2 members in
  one directory while retaining strict read compatibility with flat v1 bundles.
- Distinguish onboarding-captured engine metadata from original target `.build.json` byte streams
  in result manifests and bundle documentation.

### Added

- Explicit preview/apply physical-source readiness validation backed by two-topology fixed-N raw
  recomputation, immutable evidence artifacts, stale-identity invalidation, CLI/API/UI controls,
  and source-honest metric caveats.
- Cross-platform, standard-library `labctl` lifecycle with dry-run/approval boundaries.
- Complete checksummed tar-over-OpenSSH deployment and clean-device readiness reports.
- Immutable device identity, component readiness, effective run provenance, and result bundles.
- Versioned application/source/workload/metric catalog and offline vendored chart assets.
- Agent-neutral canonical skills with checked Claude discovery adapters.
- Windows/macOS/Linux controller CI and field release documentation.
- Reviewed catalog-owned platform build profiles and host-runnable native/engine contract gates.

### Changed

- HSB → V4L2 → synthetic is the explicit source-priority contract.
- Both single-process and distributed UCXX topologies are mandatory smoke/release gates.
- Deadline budget derives from effective source FPS.
- `setup_complete` and host ID are compatibility fields, not readiness or historical identity.
- Operational/platform readiness is distinct from per-metric source timing qualification.
- HSB `t1 - t0` is labeled an experimental timestamp observation; same-clock `tm - t0` is the
  comparison-grade sensor-readout metric.

### Fixed

- Distributed requested/effective configuration drift, simulated chunk propagation, and sidecars.
- Wire v3 parser agreement, invalid record rejection, quiet-capture lifecycle, and atomic state.
- Native Windows path/subprocess portability and browser runtime CDN dependency.
- Stale agent deployment sequence, service names, UI button names, and documentation references.
- Fail-open USB node discovery and stale standalone lifecycle identities used by later smoke runs.
- Fresh-target application builds now keep their writable build mount outside the read-only
  source mount, avoiding an OCI mountpoint failure before the first build tree exists.
- DA3 engine builds pin an ARM64 validator with ONNX IR 12 support, prove that support before
  model export, and record the ONNX/ONNX Runtime/IR/opset identities in engine provenance.

## 0.1.0 - 2026-08-06

- First field-readiness baseline. This tag is reserved for the release commit after every gate in
  `docs/release-checklist.md` passes; the changelog entry does not by itself declare a release.
