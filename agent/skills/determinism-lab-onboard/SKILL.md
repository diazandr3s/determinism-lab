---
name: determinism-lab-onboard
description: Safely onboard a fresh NVIDIA Linux target through discovery, deployment, builds, clock qualification, and two-topology smoke tests.
---

# Onboard a measured device

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

Use `labctl` as the executable source of truth. Work from the controller. Never improvise a
partial `scp`/`rsync` deployment or edit the target checkout.

1. Collect the SSH alias and display name. T7000, T5000, and DGX Spark are recognized from target
   facts; an unknown compatible device is valid but experimental and requires all build overrides.
2. Register with an immutable UUID:

   ```text
   <python> -m labctl host add <ssh-alias> --name <name>
   <python> -m labctl host add <ssh-alias> --name <name> --apply
   ```

3. Run `<python> -m labctl doctor target <host>`. Stop for missing Docker/NVIDIA runtime access,
   `tar`, `sha256sum`, `base64`, `bash`, `timeout`, `find`, `stat`, or `nvidia-smi`; do not install
   them without explicit user authorization. Missing `v4l2-ctl` is source-specific and makes USB
   probing unavailable rather than failing synthetic/HSB onboarding.
   If HSB is expected, follow the separate
   [target prerequisite contract](../../../docs/target-prerequisites.md) before claiming that
   source ready. NIC addressing/routes, PTP ownership, kernel/device permissions, services, and
   any other privileged target change require explicit owner approval; onboarding approval does
   not authorize them implicitly. Re-run the target doctor and source probe after an approved
   prerequisite change instead of trusting the intended state.
4. Preview the complete workflow:

   ```text
   <python> -m labctl onboard <host>
   ```

5. Explain approvals before applying:

   - `--apply` permits deployment, builds, and smoke runs.
   - `--allow-network` permits controlled image/model downloads on the target.
   - `--approve-image-replace` is needed only with `--rebuild-image`; a backup tag is made.
   - `--approve-sudo` installs/starts the clock-lock service.
   - `--allow-unlocked` is an explicit alternative and makes the device experimental.

6. Apply only the approvals the user granted. The usual qualified command is:

   ```text
   <python> -m labctl onboard <host> --apply --allow-network --approve-sudo
   ```

   For an unrecognized device, also require `--gpu-mode <igpu|dgpu>`, `--gpu-target <label>`,
   `--hololink <on|off>`, and `--cuda-arch <compute-capability>`.

The orchestration is idempotent: controller and target doctors; staged checksummed deploy; verified
immutable image; HSB probe, then format-enumerated USB/V4L2, then synthetic fallback; both app
binary identities; both approved DA3 engine identities; clock-service setup; and exact-count
critical plus bounded valid DA3-BASE AI activation/drop smoke in single-process and distributed
topology. It writes
`results/readiness/<device-uuid>.json` after every step.

The exact-count synthetic baseline/load smoke in **both** topologies is mandatory even when HSB or
V4L2 is the intended demo source: it separates application/deployment readiness from physical
capture readiness. At handoff, state each path independently—controller, target prerequisites,
single-process synthetic, distributed synthetic, AI engines/load, clock service, HSB, and V4L2—as
`ready`, `experimental`, `unavailable`, or `not tested`; never collapse them into “setup passed.”

Operational/platform readiness is not HSB metric qualification. Even on an operationally ready
device, HSB source-timestamp → memory remains an experimental observation: PTP evidence bounds
clock alignment but does not establish the RoCE receiver-event semantics. Use same-FPGA-clock
sensor readout (`tm - t0`) for a comparison-grade physical-source duration. Readiness is not the
old integer host slot and historical data must never be joined on `host_id`.
