---
name: determinism-lab-smoke-test
description: Prove the standard application writes valid records with synthetic input in single-process and distributed UCXX topologies.
---

# Smoke-test a target

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

Smoke is mutating: it stops current runs and starts short synthetic runs. Never invoke it during a
benchmark or without the user's approval.

```text
<python> -m labctl smoke <host> --load
<python> -m labctl smoke <host> --load --apply
```

The command always uses synthetic input so cabling cannot hide an application regression. It runs
single-process first and distributed UCXX second, requires exact contiguous frame counts, a valid
sidecar, and meaningful DA3-BASE AI records, and stops all units after each case. Evidence must
match the registered device UUID plus current deployment, image, binary, and engine identities.
Both must pass. A no-load smoke is useful diagnostics but does not establish full onboarding
readiness. Physical HSB/USB smoke is additional coverage, not a substitute for this invariant
baseline.

If either topology fails, preserve the readiness report and use `determinism-lab-troubleshoot`.
Do not mark setup complete manually and do not accept an old run file as evidence. A successful
registered smoke atomically refreshes readiness; rebuilds make it stale again.
