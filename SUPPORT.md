# Support policy

Determinism Lab is currently supported for authenticated internal field-team use within the
boundaries in `docs/support-matrix.md`.

## Getting help

1. Run controller doctor, target doctor, and probe with `--json`.
2. Attach the redacted `results/readiness/<device-uuid>.json`, exact `labctl --version`, Git commit,
   controller OS/Python version, target product/kernel, and first failing command to an issue in
   this repository's internal tracker.
3. For a measurement dispute, attach the result bundle and its checksum validation. Do not attach
   `dashboard/registry.json`, private addresses, SSH aliases, credentials, or unrestricted logs.

Maintainers triage correctness/data-integrity and security defects before new hardware/features.
There is no guarantee for modified launchers, unreviewed platform profiles, unlocked results,
missing effective manifests, or dashboards exposed beyond loopback.

Hardware flashing, driver installation, OS provisioning, corporate network access, and physical
cabling are owned by the device/site team and follow their approved support processes.

