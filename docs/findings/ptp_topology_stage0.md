# PTP topology — Stage 0 findings (2026-07-22, measured on the bench)

## Setup
- Each host runs `ptp4l` (L2, `hsb-ptp.conf`) on its HSB-facing NIC and assumes **PTP grandmaster**
  (HSB FPGA is PTP receiver-only, per hololink docs — confirmed).
- `phc2sys -c <iface> -s CLOCK_REALTIME -O 0` copies the host system clock into the NIC PHC,
  so each HSB channel's timestamps are in **that host's CLOCK_REALTIME domain**.
- HW timestamping works on both NICs (CX-7 `enP4p3s0f1np1` and MGBE `mgbe0_0`); phc2sys offset on
  T7000 settled at ~84 ns within seconds.

## Experiment: one board, two masters — shared clock or per-port?
Both hosts ran masters simultaneously; both channels reported PTP status reg `0x188 = 0xf` (enabled+synced).
Then Mini's ptp4l was stopped for 45 s: **Mini's channel dropped to 0x0 while T7000's channel stayed locked.**
Restarting Mini's ptp4l re-locked its channel (0xf) within ~20 s.

**Conclusion: per-channel clock domains.** Each HSB data-plane controller disciplines to its own host's
master only; masters do not fight, and there is no board-wide shared clock across the two SFP+ ports.

## Implications for the demo
1. **Per-host latency measurements (t0/t1/t2) are fully valid on every host** — HSB timestamps and host
   `CLOCK_REALTIME` share one clock domain per host. All jitter/histogram claims are unaffected.
2. **Cross-host absolute latency comparison** = how well the two hosts' CLOCK_REALTIMEs agree.
   - T7000 mgmt NIC (r8168) has **no PHC** → host-to-host PTP over the LAN is software-timestamped
     on that side; expect tens-of-µs agreement, not sub-µs.
   - Plan: chrony peering (or SW-timestamped ptp4l) over the mgmt LAN + continuous offset estimation
     published in the 1 Hz status stream; dashboard shows "absolute comparison valid to ±X µs" and greys
     absolute cross-host means if the bound is too weak. Jitter width comparisons are offset-invariant.
3. Watch item (internal reports): ptp4l userspace on MGBE can inflate the RT latency tail on the Mini —
   measure with/without (sync-then-holdover) at Stage E and disclose.
