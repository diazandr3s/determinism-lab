# Findings — what was measured, and what turned out to be true

Findings, not documentation. Each file records a measurement and what it settled; the code and
its comments are where the current design is explained.

> **These lived in `env/` until 2026-08-05**, mixed in with the provisioning scripts. Those are
> now under `scripts/`, and this directory is only the evidence. Older commits and any external
> link will say `env/<name>.md`; the file is the same one.

> **Names changed on 2026-07-29.** Documents written before then say `critical_under_load` (now
> `critical_path`) and `critical_ucxx` (now `critical_path_distributed`). They are left as
> written: a record of a measurement should say what was actually run at the time, and silently
> back-dating names into it would make the record less trustworthy, not more.

**Read the "current" column first.** Several of these are superseded and say so at the top, but a
superseded document does not stop being findable — and on the photon→memory question there are
five, four of which reached conclusions that were wrong. Two of those opened by declaring
themselves final. That is not a filing accident; it is what the investigation actually looked
like, and it is worth seeing before trusting a confident-sounding header.

## The photon→memory saga — read this one

| Document | Status |
|---|---|
| [`ptp_two_hosts_one_bridge.md`](ptp_two_hosts_one_bridge.md) | **CURRENT.** One bridge cabled to two hosts puts both in a single PTP domain with one elected grandmaster, so a bad clock on *either* host corrupts photon→memory on *both* |
| [`two_masters_one_counter.md`](two_masters_one_counter.md) | Superseded. The Mini's dead `phc2sys` — a real cause, and the packet capture that proved it, but only one night's instance of the general problem |
| [`ptp_locked_but_timestamps_drift.md`](ptp_locked_but_timestamps_drift.md) | Superseded in part. The measurement (offset flat to ±29 ns while `t1−t0` moved 389 ms) is sound and was the turning point; the conclusion drawn from it was not |
| [`clock_drift_not_bridge_backlog.md`](clock_drift_not_bridge_backlog.md) | Wrong, with a caveat added the same day. A growth *rate* cannot name a *cause* — drift and genuinely-growing latency have identical signatures |
| [`hsb_transport_power_cycle.md`](hsb_transport_power_cycle.md) | Wrong. The "plateau" it reports was a tool re-reading a file that had stopped growing |

The lesson that outlived all five: **`t1−t0` alone can never settle this.** What did settle it was
a second independent signal on the same timeline (`--ptp-monitor`) and then measuring the physical
quantity instead of the instrument (`--latency-probe` steps the sensor gain; the change lands in
29.7 ms, ~1.8 frames, while the timestamps claimed 690 ms).

## Platform and capture

| Document | What it settles |
|---|---|
| [`capture_paths_and_hsb_findings.md`](capture_paths_and_hsb_findings.md) | Which ingest each platform uses and why; CoE remains opt-in because the bridge has never emitted a CoE frame here |
| [`how_each_span_is_measured.md`](how_each_span_is_measured.md) | Exactly where t0/t1/tf/t2/ai are stamped, per platform. Start here before questioning any number |
| [`igpu_graphics_separation.md`](igpu_graphics_separation.md) | iGPU/dGPU split on IGX Thor. **Nothing applied** — findings only |
| [`gpu_clock_locks.md`](gpu_clock_locks.md) | Why clocks must be locked to a *sustainable* value before any A/B |

## Workload and knobs

| Document | What it settles |
|---|---|
| [`green_context_sm_sweep.md`](green_context_sm_sweep.md) | Does the right SM split depend on the workload? |
| [`nbody_knee_sweep.md`](nbody_knee_sweep.md) | There is no knee: 47 SMs serve 16k–192k bodies; 16 SMs is a ceiling costing 2×–6.5× |
| [`distributed_ucx_findings.md`](distributed_ucx_findings.md) | Why Holoscan *fragments* were 86× worse (AppDriver disables CUDA IPC on iGPU). The code it measures has been deleted; the finding is the point |

## Data and tooling

The CSVs beside these documents are the raw measurements behind the sweeps — `nbody_knee_sweep_data.csv`,
`hsb_transport_soak.csv`, `probe_gain_steps.csv`, `ptp_offset_during_run.csv`. Nothing reads them; they
are here so a number in a table can be checked rather than taken on trust.

The provisioning scripts these documents refer to live in **`scripts/`**: `check_versions.sh`,
`inventory.sh`, `nic_setup.sh`, `install_ptp_service.sh`, and `hsb-ptp.conf` (a reference copy — the
service script writes its own).

**There is no `hosts.yaml` any more, and no example of one.** It carried management IPs,
sensor-bridge MACs and a devkit serial into a public repo, and — the part that decided it —
*nothing read it*. A hand-maintained inventory that no tool consults is a file that goes stale
without anyone noticing.

Machines are described in **`dashboard/server/platform_profile.py`**, which the dashboard and
`scripts/smoke_test.py` both load. Python rather than YAML on purpose: PyYAML is not installed on
a bare laptop, the reasoning behind each value belongs next to it as a comment, and dataclasses
give the fields names and defaults. Nothing sensitive lives there — ssh aliases resolve through
`~/.ssh/config`, and the capture layer reads the bridge's MAC from enumeration metadata rather
than from configuration.
