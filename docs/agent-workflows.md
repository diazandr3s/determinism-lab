# Agent workflows

Canonical instructions live in `agent/skills/`. Agent-specific directories contain discovery
adapters only, enforced by `<python> agent/sync_skills.py --check` (`py -3` on Windows,
`python3` on macOS/Linux; Python 3.11+).

## Lifecycle

| Stage | Canonical skill | Required postcondition |
|---|---|---|
| Controller | `determinism-lab-start-here` | controller doctor passes; offline loopback UI renders |
| Device | `determinism-lab-onboard` | immutable identity and component readiness report |
| Deploy/build | `determinism-lab-setup` | activated deployment identity; current binary identities |
| AI engines | `determinism-lab-build-engines` | SMALL/BASE provenance matches image and target |
| Smoke | `determinism-lab-smoke-test` | exact critical plus bounded valid DA3-BASE AI activation/drop evidence from both topologies |
| Benchmark | `determinism-lab-benchmark` | fixed-sample qualified result bundle |
| Failure | `determinism-lab-troubleshoot` | first failing layer identified with preserved evidence |

## Agent rules

- Discover repository/system facts before asking a user.
- Ask only for identity, hardware ownership, and approvals that cannot be inferred safely.
- Show the default dry-run before adding `--apply`.
- Explain every additional approval in the command; never infer network, sudo, image replacement,
  firmware, driver, or NIC authority.
- Use structured JSON output when another agent or automation consumes a command.
- Never use a passing single-process run as evidence distributed mode works.
- Never use synthetic success as evidence a physical source or PTP is ready.
- Never call an unlocked or manifest-mismatched result qualified.
- Treat operational/platform readiness separately from per-metric qualification. An active PTP
  service never proves cross-clock receiver-event semantics. HSB source-timestamp → memory remains
  experimental; same-clock sensor readout is the physical-source comparison metric.
- For a determinism claim, use at least three repeats and change one independent variable. One
  repeat describes only the observed within-run distribution and is an exploratory demo.

## Clean-room acceptance prompt

A field agent should be able to receive only the repository, an SSH alias, display name, family
when known, and the user's explicit approvals. It should then:

1. initialize/verify submodules;
2. run both doctors;
3. create an immutable registry identity;
4. deploy and verify every build dependency;
5. build or reuse the image idempotently;
6. probe HSB and V4L2 in priority order;
7. build both apps and both approved engines;
8. configure clocks and record source-specific PTP prerequisites without treating service state as
   run evidence;
9. pass exact-count critical and bounded valid DA3-BASE AI activation/drop smoke in both synthetic
   topologies;
10. produce the first result bundle without undocumented file transfer.

Claude and Codex should reach the same `labctl` postconditions. If either guide requires a shell
recipe absent from the canonical skill, add a typed `labctl` operation rather than copy the recipe.
