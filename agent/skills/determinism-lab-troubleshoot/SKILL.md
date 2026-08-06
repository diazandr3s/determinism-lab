---
name: determinism-lab-troubleshoot
description: Diagnose controller, SSH, source, build, topology, timing, and result-integrity failures without unsafe target changes.
---

# Troubleshoot with evidence

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

Start read-only and preserve the first failing output.

1. `<python> -m labctl --json doctor controller`.
2. `<python> -m labctl --json doctor target <host>`.
3. `<python> -m labctl --json probe <host>`; confirm HSB was attempted before USB and the selected
   source matches the hardware. An image-missing HSB probe is unknown, not proof no bridge exists.
4. Inspect `results/readiness/<device-uuid>.json` for the first failed step.
5. Use current unit names only: `critical-path`, `dist-critical`, `dist-ai`, `dist-cam`, and
   `dist-depth`.

Symptom routing:

| Symptom | First evidence to verify |
|---|---|
| Controller doctor fails | Python 3.11+, Git, OpenSSH, initialized submodules, vendored UI assets |
| SSH fails | `ssh -G <alias>` and a manual BatchMode connection; key, port, ProxyJump |
| Build cannot find UCXX/Hololink | complete deployment manifest and target checksum verification |
| HSB produces no frames | announced IP, expander/sensor index, interface route, PTP services |
| USB produces no frames | `v4l2-ctl` present and a `/dev/videoN` that enumerates capture formats; a node alone is not detection |
| Distributed alone fails | `dist-critical` first; then UCXX port and `dist-ai` lifecycle |
| AI chart empty | both approved engines exist for the actual target architecture |
| Source→memory observation drifts | PTP evidence and timestamp coherence; keep HSB result experimental because receiver-event semantics are unresolved |
| Results rejected | effective manifest mismatch, schema/wire version, invalid timestamp/frame counts |
| Smoke asks for old hashes | registered lifecycle readiness; rerun deploy/build stages, then `smoke --load` |

Do not fix by disabling a requested workload, changing the source, accepting unknown arguments, or
editing a sidecar. Any mutation returns to its owning setup skill and its approval boundary.
