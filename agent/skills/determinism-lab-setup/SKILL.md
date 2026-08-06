---
name: determinism-lab-setup
description: Deploy the complete repository build inputs and rebuild both Holoscan application topologies on a registered target.
---

# Deploy and build applications

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

Use after onboarding or whenever target binaries may be stale.

1. `<python> -m labctl doctor controller` and `<python> -m labctl doctor target <host>`.
2. Stop if the Hololink submodule is uninitialized. Deployment must include `src/`, `scripts/`,
   `external/operators/`, `external/hololink/`, and the descriptor catalog.
3. Preview and apply:

   ```text
   <python> -m labctl deploy <host>
   <python> -m labctl deploy <host> --apply
   <python> -m labctl build-apps <host>
   <python> -m labctl build-apps <host> --apply
   ```

`deploy` creates a content manifest, streams a Python-created tar archive through OpenSSH, and
runs target-side symlink defense and SHA-256 verification in a staging generation before atomic
activation. It preserves build/model/result state and the prior managed generation. It needs no
controller Bash, rsync, or scp. `build-apps` stops the measured workload first, uses the catalogued
Hololink/CUDA profile for a recognized family, builds both `critical_path` and
`critical_path_distributed`, and records both executable SHA-256 identities.

Successful standalone deployment invalidates registered application/smoke readiness; a successful
rebuild records the new identities and keeps smoke stale. Never build while measuring. Finish
through `determinism-lab-smoke-test`: preview `<python> -m labctl smoke <host> --load`, review it,
then repeat the exact command with `--apply`.
