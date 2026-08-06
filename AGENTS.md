# Determinism Lab agent contract

This repository is operated through `<python> -m labctl`, where `<python>` is `py -3` on Windows
or `python3` on macOS/Linux and must report Python 3.11 or newer. Treat `agent/skills/` as the
canonical agent instructions; `.claude/skills/` contains generated discovery adapters only.

## Required behavior

- Read `agent/skills/determinism-lab-start-here/SKILL.md` for a new controller and
  `agent/skills/determinism-lab-onboard/SKILL.md` for a new measured device.
- Run `<python> -m labctl doctor controller` before any target workflow.
- Address targets through key-based OpenSSH. Host aliases, `IdentityFile`, non-default ports, and
  `ProxyJump` belong in OpenSSH configuration or the matching global `labctl` options.
- For every mutating command that supports `--apply`, run it once without `--apply`, review its
  dry-run, and only then apply it. Commands with no preview mode run directly; never invent an
  unsupported `--apply` flag.
- Never add approval flags on a user's behalf. Image replacement, target downloads, sudo/service
  changes, and unlocked measurement each have separate, named approvals.
- Never install drivers, Docker, NVIDIA Container Toolkit, OS packages, reflash hardware, or alter
  a target network interface unless the user explicitly authorizes that exact action.
- Do not edit source on measured devices. `labctl deploy` is a checksummed, one-way transfer from
  this checkout and is the source of truth.
- Stop measurements before builds. Never compile, probe, read logs, or transfer files during a
  benchmark capture.
- A successful process start is not readiness. Require exact-count critical records plus bounded,
  valid DA3-BASE AI activation/drop evidence in both synthetic topologies, matched to current
  immutable component identities. The soft-real-time AI branch may intentionally skip admission
  when it is over budget; critical evidence must never skip or be truncated.
- Keep operational/platform readiness separate from metric qualification. Unlocked clocks make a
  row experimental. HSB source-timestamp → memory remains an experimental observation even with
  PTP because receiver-event semantics are unresolved; compare same-clock sensor readout instead.
- For a determinism claim, use at least three repeats, the same statistic across rows, and one
  changed independent variable. A one-repeat quick demo is exploratory.
- No shared lock currently excludes standalone `labctl` lifecycle actions from dashboard capture;
  obey the no-build/deploy/probe/log-transfer measurement boundary explicitly.
- Export and share result bundles, not loose CSV screenshots. Never commit registry addresses,
  SSH aliases, raw results, credentials, or generated TensorRT engines.

Run `<python> agent/sync_skills.py --check` after changing any canonical skill. See
`docs/agent-workflows.md` for lifecycle and acceptance criteria.
