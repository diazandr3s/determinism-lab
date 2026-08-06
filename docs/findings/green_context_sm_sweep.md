# Green-context SM sweep — does the right split depend on the workload?

> **Current interpretation note (2026-08-06):** this dated sweep recorded `tf→t2`. `tf` is an
> asynchronous preparation-enqueue stamp, so those values include any pending preparation and are
> not kernel-only latency. The relative sweep remains evidence about the tested combined stage and
> the realizability of SM partitions; new comparison claims must use the qualified `t1→t2`
> Critical Host Path metric and preserve the original workload/provenance controls.

Measured 2026-07-26 on the T7000 dGPU (RTX PRO 6000, 188 SMs). Question raised by Zhijin: we
assumed a fixed `[critical=16, load=172]` partition — shouldn't it vary with the critical workload
(ROI vs N-body, body count) and with DA3's resolution?

**Answer: yes, and the fixed split is actively harmful for the heavy kernel.**

## Method

`KNOBS=k3` with `CRITICAL_SMS` swept over 16 / 47 / 94 / 141 (load gets 188 − that), AI fixed at
DA3-BASE @714. Each run measures the `tf → t2` span (an asynchronous composite diagnostic; it was
historically described as the application kernel alone, but the current contract does not place a
GPU-completion boundary at `tf`) plus the AI branch. ~45 s settle, then 30 samples; first 3 dropped
as warmup.

## Results

| crit SMs | load SMs | N-body @128k | std | ROI mean | std |
|---|---|---|---|---|---|
| 16 | 172 | **76.49 ms** | 0.02 | 0.51 ms | 0.23 |
| 47 | 141 | **13.26 ms** | 1.82 | 0.52 ms | 0.44 |
| 94 | 94 | **17.41 ms** | 0.11 | 0.49 ms | 0.26 |
| 141 | 47 | **15.33 ms** | 2.29 | 0.45 ms | 0.27 |

Reference: N-body @128k with no green context at all is **13.01 ms**.

## What this establishes

1. **ROI mean is completely insensitive** to its SM allocation — 0.45–0.52 ms across a 9× range.
   It is not SM-bound, which is why the fixed `[16, 172]` split has never hurt: the DEFAULT kernel
   happens to be the one that does not care.
2. **N-body @128k falls off a cliff below ~47 SMs.** At 16 SMs it takes **76.49 ms**, a 5.8x
   penalty versus the unpartitioned 13.01 ms, with `std 0.02` — a hard compute ceiling, not jitter.
   So with the N-body kernel selected, K3 as currently configured makes the headline number nearly
   six times worse while claiming to improve determinism.
3. **Above ~47 SMs this sweep cannot rank the options.** 13.26 / 17.41 / 15.33 is non-monotonic and
   two of the three have std 1.8–2.3, so the spreads overlap. The honest statement is "≥47 is
   enough, more does not clearly help" — NOT "47 is optimal".

## Confounds — read before extending this into a formula

- **Partition granularity changes with the request.** The driver log shows
  `min_sm_count: 4, expected_groups: 47` for the 16/172 split but `min_sm_count: 2,
  expected_groups: 94` for 94/94. So these runs do not vary SM count alone; they also vary how the
  device is grouped. Any precise model needs this pinned first.
- **The AI column is unusable in the N-body rows.** It reads 130–485 ms throughout, because 128k
  N-body plus DA3 exceeds the 16.7 ms frame budget and the pipeline queues. That is the
  over-budget regime, not DA3's SM sensitivity. From the ROI rows — where the system is inside
  budget — DA3 @714 looks fairly insensitive too (7.94 ms on 47 SMs vs 8.16 ms on 172), but the
  resolution dial has not been swept.

## Implemented policy (current reviewed T7000 profile)

The reviewed T7000 platform profile now selects a floor driven by the critical kernel's demand:

- `off` / `roi` → keep a small critical partition (16). It is genuinely free, and it maximises the
  AI's share, which is what the demo is about.
- `nbody` → **47 SMs**, independent of body count in the reviewed range. At 128k, less is
  catastrophic.
- DA3 takes the remainder; the data so far says it tolerates that well.

This is explicit reviewed platform character, not a portable formula. Other GPUs retain their own
profile defaults or remain experimental until swept; 47 of 188 SMs has no automatic analogue on a
different device.

## Still to measure

- ~~Body count at fixed 47 SMs, to place the knee (is 47 the floor for 128k specifically, or for
  N-body generally?).~~ **Done 2026-07-28 — see `nbody_knee_sweep.md`.** There is no knee: 47 SMs
  is free from 16k to 192k, and 16 SMs is a fixed ceiling that costs 2× even at 16k. Two things
  above need amending in light of it: the implemented default does **not** need to scale with body
  count (47 flat is enough, so the rule is one constant per kernel), and the "≥47 is enough, more
  does not clearly help" conclusion now rests on 2000 samples per point rather than 30.
- DA3 resolution against load SMs, inside budget, to confirm the AI side really is insensitive.
