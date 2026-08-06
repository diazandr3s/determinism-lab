---
name: determinism-lab-benchmark
description: Register, run, qualify, and export deterministic fixed-sample benchmark comparisons through the local dashboard.
---

# Run a benchmark

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

Use only after operational readiness shows the current deployment, both topologies, clocks,
required engines, and load smoke ready. Source-specific metric qualification is evaluated per row.

1. Start the dashboard: `<python> -m labctl dashboard`.
2. Define one JSON run request. Change exactly one independent variable between comparison points.
   Use at least three repeats and the default 2,000 samples for a determinism claim. One repeat is
   useful for a quick demo of within-run jitter only and must be labeled exploratory. Start from
   the [canonical request and field schema](../../../docs/benchmark-request.md); repeats, samples,
   and labels are registration arguments, not request fields.
3. Preview and register it:

   ```text
   <python> -m labctl benchmark register <host> --config-file request.json --label <label> --repeats 3
   <python> -m labctl benchmark register <host> --config-file request.json --label <label> --repeats 3 --samples 2000 --apply
   ```

4. Preview and run the queue with `<python> -m labctl benchmark run --host <host>`, then add
   `--apply`. Whole-lab runs omit `--host`; selected IDs use repeated `--experiment-id`.
5. During capture, do not probe, open remote logs, build, deploy, or transfer per-frame data.
6. Reject a result when requested and effective configuration differ, the effective manifest is
   missing/incompatible, records are invalid/short, clocks are unlocked, or a source-specific
   metric lacks its required evidence. HSB source-timestamp → memory remains experimental even
   with PTP because receiver-event semantics are unresolved; compare same-clock sensor readout
   (`tm - t0`) for the physical-source duration. For AI-load points, review the visible admission
   drop flag and exported accepted/attempted/drop percentages; fixed-N AI latency covers accepted
   work and must never be read as proof that every input was admitted. Use the full `t2 - t1`
   Critical Host Path for latency/deadline comparisons; the two `tf` handoff components are
   asynchronous experimental diagnostics. Distributed AI begins after UCXX receive and lacks
   upstream sender/network-drop accounting, so never compare it with the single-process AI span
   as an end-to-end topology result.
7. Export a self-contained bundle:

   ```text
   <python> -m labctl benchmark export --host <host>
   ```

Modern dashboards return a provenance-complete ZIP. A legacy dashboard is wrapped explicitly as
`legacy_unverified`; never present that fallback as equivalent evidence. Deadline budget comes
from effective source FPS, not a hardcoded 60-fps assumption. Compare the same p50, p99, standard
deviation, maximum, or absolute-jitter statistic across repeat rows; the lab does not manufacture
one determinism score. P99 needs roughly 1,000 or more samples, while p99.9 needs at least 10,000
and is not reported.
