# Physical platform release evidence

The catalog says which platform families have reviewed build profiles. It does not certify an
individual device or prove that the current commit passed hardware tests. A field operator may
call a device **hardware-qualified** only when the release owner supplies a current private
attestation matching all fields below. Otherwise report the physical gate as `not tested` and use
the repository's `experimental` result labels where applicable.

Do not commit the completed record: it contains device UUIDs/serials, target aliases, and artifact
locations. Store it in the team's approved private release system.

## Required attestation fields

```text
release_id:
approved_by:
approved_at_utc:
repository_commit:             # exact 40-hex commit
dependency_lock_sha256:
platform_family:               # catalog platform ID
qualification_scope:           # exact_environment_qualified (profile_reviewed alone is insufficient)
profile_review_reference:
device_identity_private_ref:   # private inventory/readiness record, not a raw serial here
hardware_model_and_revision:
cpu_architecture:               # for example x86_64 or aarch64; observed value, not inferred
base_os_or_l4t_release:
os_release:
kernel_release:
preempt_rt_evidence:
firmware_release:
bios_or_uefi_release:
nvidia_driver_version:
docker_version:
nvidia_container_toolkit_version:
holoscan_sdk_version:
cuda_version:
container_image_id:            # immutable sha256:...
deployment_content_sha256:
single_process_binary_sha256:
distributed_binary_sha256:
DA3_SMALL_engine_sha256:
DA3_BASE_engine_sha256:
clock_attestation_profile:
controller_matrix_run_url:
native_windows_clean_room_artifact:  # required for field-wide; may be deferred for limited pilot
real_browser_session_artifacts:      # Windows/macOS/Linux scope recorded explicitly
synthetic_single_load_smoke_artifact:
synthetic_distributed_load_smoke_artifact:
physical_HSB_smoke_artifact:   # unavailable/not-tested with reason is allowed
physical_V4L2_smoke_artifact:  # unavailable/not-tested with reason is allowed
selected_physical_source:      # current HSB, V4L2, synthetic, or unavailable
validated_physical_sources:    # independently current HSB/V4L2 paths
physical_validation_policy:    # physical-baseline-2topology-3x2000/v3
physical_validation_artifacts: # immutable checksummed private artifacts keyed by source
physical_validation_scope:     # physical_and_synthetic, synthetic_only, or none
physical_metric_caveat:        # preserve HSB experimental / V4L2 unavailable semantics
gdm_attestation_policy:        # determinism-lab/graphics-attestation/v2 for comparison rows
exceptions_and_expiry:
```

Record observed versions exactly as emitted by the approved inventory/doctor and link to the
private raw evidence. Do not fill an unknown field from a family assumption. Distinguish
`profile_reviewed` (the catalog build profile was reviewed) from `exact_environment_qualified`
(this commit passed on this recorded device/software baseline); only the latter closes the
individual hardware gate. `physical_and_synthetic` is the legacy scope for the selected path. The
source-keyed artifacts and validated-source list identify every independently current path; none
of these is an end-to-end sensor-latency claim or a metric-level override.

## Acceptance rule

The owner checks every item in [release-checklist.md](release-checklist.md), including exact-count
DA3-BASE synthetic smoke in both topologies, current per-GPU clock evidence, and the applicable
physical-source tests. Hashes must match the current onboarding readiness report and result bundle;
a family name, an active service, or a prior release is not a substitute. Any source unavailable on
that device stays explicitly `unavailable` or `not tested` rather than blocking independent
synthetic host-path readiness.

A read-only doctor or inventory confirms prerequisites only. It does not substitute for the exact
commit's target build, both-topology load smoke, physical-source smoke where applicable, or bundle
verification. If any recorded baseline component changes, repeat the affected gate and issue a new
or explicitly amended attestation instead of carrying qualification forward silently.

Agents and operators must include the release ID and repository commit in handoff notes. If the
private record cannot be obtained or does not match, they must not infer that the hardware gate
passed from `catalog/catalog.json`.
