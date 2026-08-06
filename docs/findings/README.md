# Findings index

These are dated research records, not current operational instructions. The current contracts are
`README.md`, `catalog/catalog.json`, `docs/architecture.md`, and `labctl`. Historical names and
commands remain inside a finding when they identify what was actually measured.

Status meanings:

- **Current:** still supports a present design or operational decision.
- **Superseded:** evidence may be useful, but a later finding or implementation changed its
  conclusion.
- **Historical:** records a removed experiment or one-time bring-up; do not operate from it.

## Timing and HSB clock investigation

| Finding | Status | Current interpretation |
|---|---|---|
| [ptp_two_hosts_one_bridge.md](ptp_two_hosts_one_bridge.md) | **Current** | One bridge/two masters is one PTP domain; run only a verified clock topology |
| [two_masters_one_counter.md](two_masters_one_counter.md) | Superseded | Dead `phc2sys` was one instance of the broader shared-domain issue |
| [ptp_locked_but_timestamps_drift.md](ptp_locked_but_timestamps_drift.md) | Superseded | Measurement was useful; original conclusion was incomplete |
| [clock_drift_not_bridge_backlog.md](clock_drift_not_bridge_backlog.md) | Superseded | Growth rate alone cannot distinguish drift from latency |
| [hsb_transport_power_cycle.md](hsb_transport_power_cycle.md) | Superseded | Plateau came from re-reading a stopped file |
| [how_each_span_is_measured.md](how_each_span_is_measured.md) | Superseded | Historical diagnosis only; stamp locations and HSB absolute-latency conclusions are obsolete |
| [ptp_topology_stage0.md](ptp_topology_stage0.md) | Historical | Early topology observations before the two-host result |
| [dashboard_footprint_on_measured_hosts.md](dashboard_footprint_on_measured_hosts.md) | **Current** | Quiet capture suspends continuous tails/probes but retains one fixed-N remote SSH reader; its separate effect is not yet isolated |

The durable lesson is that `t1−t0` alone cannot prove physical latency. PTP evidence helps diagnose
the clock relationship but does not promote the current HSB observation; comparison-grade
end-to-end physical latency still needs established event semantics and an independent physical
signal.

## Capture and platform

| Finding | Status | Current interpretation |
|---|---|---|
| [capture_paths_and_hsb_findings.md](capture_paths_and_hsb_findings.md) | **Current** | Capability distinctions behind HSB/V4L2/synthetic adapters |
| [hsb_stereo_and_bandwidth.md](hsb_stereo_and_bandwidth.md) | **Current** | Demo intentionally measures one camera/link, not stereo |
| [imx274_gain_and_exposure.md](imx274_gain_and_exposure.md) | **Current** | IMX274 image-control behavior |
| [synthetic_source_design.md](synthetic_source_design.md) | **Current** | Synthetic source boundary and single-clock semantics |
| [synthetic_udp_capacity.md](synthetic_udp_capacity.md) | **Current** | UDP chunk/capacity evidence; effective chunk must still be manifested |
| [igpu_graphics_separation.md](igpu_graphics_separation.md) | **Current finding** | Records GPU/graphics separation; does not authorize a system change |

## Workload, isolation, and determinism

| Finding | Status | Current interpretation |
|---|---|---|
| [green_context_sm_sweep.md](green_context_sm_sweep.md) | **Current with metric caveat** | Realizable SM-split evidence; historical `tf→t2` values are asynchronous composite diagnostics |
| [nbody_knee_sweep.md](nbody_knee_sweep.md) | **Current with metric caveat** | Relative evidence for the reviewed N-body profile; new comparisons use `t2-t1` |
| [gpu_clock_locks.md](gpu_clock_locks.md) | **Current** | Qualified A/B results require sustainable locked clocks |
| [distributed_ucx_findings.md](distributed_ucx_findings.md) | Historical/superseded | 86× result belongs to removed AppDriver fragments, not current UCXX roles |

## Raw evidence

- `nbody_knee_sweep_data.csv`
- `hsb_transport_soak.csv`
- `probe_gain_steps.csv`
- `ptp_offset_during_run.csv`

These CSVs support the dated findings and are not runtime inputs. Device identity/cabling now lives
in the gitignored registry with immutable UUIDs; reviewed application/source/metric/platform
relationships live in `catalog/catalog.json` and platform-character facts remain reviewed code.
