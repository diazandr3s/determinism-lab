# Support and qualification matrix

## Controller

| Platform | Runtime support | CI gate | Notes |
|---|---|---|---|
| Windows 11 native | Supported | Python 3.11–3.14 plus dashboard/Node 22 on `windows-latest` | Uses Windows OpenSSH; no WSL requirement |
| macOS current | Supported | Python 3.11–3.14 plus dashboard/Node 22 on `macos-latest` | Controller only |
| Linux x86_64 | Supported | Python 3.11–3.14 plus dashboard/Node 22 on `ubuntu-latest` | Controller need not have a GPU |
| Linux arm64 | Supported with release smoke | Same stdlib code; manual/arm runner gate | Controller need not have a GPU |

Python 3.9/3.10, Internet Explorer, PuTTY-only SSH workflows, and exposing the dashboard beyond
loopback are unsupported. Python 3.15 and later are unqualified until added to the matrix; on
Windows select 3.11–3.14 explicitly instead of using `py -3`. Node 22 exercises the vendored
JavaScript/DOM contract in CI, not a real-browser end-to-end or visual-layout test.

For the current limited field pilot, native Windows clean-room setup and a real-browser session are
explicitly deferred to a participating colleague: collecting that evidence is a pilot objective,
not a completed pilot-entry gate. Windows remains implementation- and CI-supported, but the
deferred evidence must be collected before a field-wide qualification claim. See
[limited-field-pilot.md](limited-field-pilot.md) for pilot entry and handoff, and
[release-checklist.md](release-checklist.md) for field-wide exit.

## Measured targets

| Platform descriptor | Qualification | Engine label | Image mode | Notes |
|---|---|---:|---:|---|
| `igx-thor-t7000` | Qualified after hardware release gate | `dgpu` | `dgpu` | Measured discrete GPU |
| `igx-thor-t5000` | Qualified after hardware release gate | `igpu` | `igpu` | Integrated GPU |
| `dgx-spark` | Qualified after hardware release gate | `gb10` | `igpu` | Integrated GB10 platform |
| `unknown` | Experimental | explicit operator label | explicit operator selection | Only probe-verified capabilities enabled |

“Qualified” describes a reviewed profile, not the state of every physical device. Each device also
needs current readiness for deployment, both applications, engines, clock state, source timing,
and smoke tests. Verify the current private release attestation using
[platform-release-evidence.md](platform-release-evidence.md); without it, report the physical
hardware gate as `not tested`.

## Feature matrix

| Feature | HSB | USB/V4L2 | Synthetic |
|---|---:|---:|---:|
| Single-process topology | Yes | Yes | Yes |
| Distributed UCXX topology | Yes | Yes | Yes |
| Source timestamp → memory observation | Experimental even with PTP; receiver-event semantics unresolved | Unavailable | Comparison-grade same-anchor observation |
| Sensor readout (`tm - t0`) | Comparison-grade same-FPGA-clock duration | Unavailable | Unavailable as physical readout |
| Critical host path (`t2 - t1`) | Comparison-grade for RoCE/sockets; CoE cross-transport experimental | Comparison-grade | Comparison-grade |
| Async handoff component spans | Experimental diagnostics | Experimental diagnostics | Experimental diagnostics |
| End-to-end physical sensor latency | Not currently claimed | Not currently claimed | Not applicable |
| Mandatory clean-room smoke | Additional | Additional | Yes |
| Automatic selection priority | 1 | 2 | 3 |

Within HSB, RoCE and sockets place the host arrival stamp before the separate CSI conversion
stage. The opt-in, wire-unproven CoE path currently stamps after conversion, so both the complete
Critical Host Path and receiver → prep-enqueue begin at a different boundary and must not be
compared across transports until that boundary is unified. Sensor Readout and the downstream
async component retain their independent qualifications. Both handoff components remain
experimental for every transport because asynchronous preparation may complete after `tf`.

AI timing is accepted-work latency inside each topology. In distributed mode its entry boundary
is after UCXX receive and upstream sender/network drops are not observed, so it is experimental
and must not be compared with the single-process pre-workload boundary as end-to-end AI latency.

Both `critical_path` and `critical_path_distributed` are release-critical. DA3-SMALL and DA3-BASE
are the only field-approved antagonist models. K4 is not a supported knob until an implementation
and effective-manifest activation test exist.
