# N-body knee sweep — where does the SM partition start to hurt? (A2)

> **Current interpretation note (2026-08-06):** this dated sweep used `tf→t2`. Because `tf` marks
> asynchronous preparation enqueue rather than completion, the recorded values are a combined
> preparation-completion plus critical-work diagnostic, not kernel-only latency. They remain useful
> relative evidence for the tested SM configurations; new qualified comparisons use the complete
> `t2 - t1` Critical Host Path and immutable run provenance.

Measured 2026-07-28 01:31–02:36 on the T7000 dGPU (RTX PRO 6000, 188 SMs). This closes the
question left open by `green_context_sm_sweep.md`:

> Body count at fixed 47 SMs, to place the knee (is 47 the floor for 128k specifically, or for
> N-body generally?)

**Answer: there is no knee in body count. 47 SMs is sufficient everywhere tested, and 16 SMs is
insufficient everywhere tested — including at body counts far below the 128k where the cliff was
first found.** The earlier result was not special to 128k, and neither is the fix.

## Method

That earlier sweep varied SM count at fixed 128k bodies. This one varies bodies at fixed SM count,
which is the other axis of the same surface. Three arms at every body count, so each comparison is
controlled:

| arm | what it is |
|---|---|
| unpartitioned | no K3 at all — what the kernel gets when nothing is reserved |
| K3 @ 47 SMs | the value the earlier sweep found sufficient at 128k |
| K3 @ 16 SMs | the app's default, and the one that cost 76.49 ms at 128k |

Antagonist fixed at DA3-BASE @714 (what the earlier sweep used, so the two datasets join up).
Graphics off, GPU clocks locked at 2325/13365 MHz. 43 points, 2000 samples each after a 10 s
settle, two runs per cell, every point a warm restart — run through the dashboard's benchmark
driver, which is what makes those guarantees uniform rather than aspirational.

Ordered bodies-major, arm-minor: the three arms at a given body count land within minutes of each
other, so the arm comparison cannot be explained by drift. The body-count axis absorbs drift
instead, which is what the last point in the queue is for.

**Repeatability first, because the previous attempt at this sweep had none.** Two runs of an
identical configuration differ by a median of **0.6%**, 90th percentile **3.1%**. Nothing below
3.1% is called a difference here.

**Drift over the hour: none.** The first point (16k unpartitioned, p50 0.739 / 0.755 ms, two runs a
minute apart) was re-measured last, 63 minutes later: **0.739 ms**. An hour bought no more
variation than a minute did.

For contrast, the abandoned first attempt at A2 used ~17 samples and a 40 s settle and produced
penalties of 2.45× / 0.82× / 0.40× / 0.87× / 1.02× — non-monotonic, unrankable. The difference is
entirely method.

## Historical results — asynchronous composite (tf → t2), ms

p50 / p99, range over the two runs of each cell.

| bodies | unpartitioned | K3 @ 47 SMs | K3 @ 16 SMs |
|---|---|---|---|
| 16k | 0.74–0.76 / 3.02–3.09 | 0.74–0.76 / 2.89–3.01 | 1.50–1.54 / **2.54–2.58** |
| 32k | 1.11 / 4.69–4.78 | 1.13 / 4.73–4.84 | 5.08–5.09 / 6.08–6.15 |
| 64k | 3.10–3.11 / 8.40–8.53 | 3.11–3.12 / 8.34–8.42 | 20.20–20.23 / 20.34–20.36 |
| 96k | 6.82–6.92 / 12.23–12.27 | 6.78–6.83 / 12.24–12.25 | 43.70–43.72 / 43.84–43.88 |
| 128k | 15.23–15.34 / 17.97–18.07 | 13.80–15.16 / 18.14 | 76.57–76.58 / 76.73–76.76 |
| 160k | 20.37–22.42 / 23.52–23.71 | 22.08–22.80 / 23.68–23.74 | 118.81 / 119.01–119.06 |
| 192k | 28.53–28.75 / 29.55–29.71 | 28.68–28.70 / 29.62–29.63 | 170.41 / 170.65–170.73 |

p50 penalty versus unpartitioned:

| bodies | 16k | 32k | 64k | 96k | 128k | 160k | 192k |
|---|---|---|---|---|---|---|---|
| K3 @ 47 | 1.01× | 1.01× | 1.00× | 0.99× | 0.95× | 1.05× | 1.00× |
| K3 @ 16 | 2.04× | 4.57× | 6.51× | 6.36× | 5.01× | 5.55× | 5.95× |

## What this establishes

**1. 47 SMs is free across the whole range.** Every cell is within 5% of unpartitioned, and the
90th-percentile repeatability floor is 3.1% — so the two 5% readings (128k, 160k) are the two
noisiest cells in the sweep, not a trend. There is no body count up to 192k at which reserving 141
SMs for the antagonist costs the critical kernel anything measurable. That is a stronger statement
than the earlier sweep could make, and it is the one the demo needs.

**2. 16 SMs is a hard compute ceiling, and it bites everywhere — including at 16k.** The old result
("76 ms at 128k") reads like a cliff you fall off when the kernel gets heavy. It is not. At 16k
bodies — a workload that finishes in 0.74 ms unpartitioned — 16 SMs already costs 2×. The penalty
grows to ~6.5× by 64k and then *saturates* around 5–6×, which is the signature of a fixed ceiling
rather than a knee: at 16 SMs the kernel time is essentially deterministic (std 0.07–0.14 ms,
p99 ≈ p50), so the ratio is just ceiling ÷ unconstrained-time and stops growing once the ceiling
dominates.

There is therefore **no body count at which 16 SMs becomes acceptable**. Do not look for one.

**3. The real cost of K3 @ 16 is that it halves the workload the demo can carry.** Watch where the
pipeline goes over budget:

| arm | over-budget onset | AI p50 across that step |
|---|---|---|
| unpartitioned | between 96k and 128k | 14.2 ms → 110.0 ms |
| K3 @ 47 SMs | between 96k and 128k | 14.2 ms → 110.3 ms |
| K3 @ 16 SMs | **between 32k and 64k** | 12.2 ms → 119.7 ms |

Same GPU, same antagonist. The default partition moves the ceiling from ~128k down to ~64k. Framed
for a customer: the determinism knob as shipped costs half the achievable workload, and buys
nothing the 47-SM setting does not.

**4. A genuine determinism trade, visible at exactly one point.** At 16k, K3 @ 16 SMs is 2× slower
at the median and *tighter in the tail*:

| 16k bodies | p50 | p99 | std | max |
|---|---|---|---|---|
| unpartitioned | 0.74 | 3.02–3.09 | 0.73–0.78 | 4.86–11.57 |
| K3 @ 47 SMs | 0.74 | 2.89–3.01 | 0.76–0.78 | 9.22–13.09 |
| K3 @ 16 SMs | **1.50** | **2.54–2.58** | **0.24–0.41** | **4.04–12.05** |

That is the knob doing literally what it advertises — converting variance into latency. A ~16% p99
improvement for a 2× median cost. It is worth knowing this is real, because it is the honest
version of the K3 pitch; it is also worth knowing it is the *only* body count where the trade pays.
By 32k the partitioned p99 is worse as well (6.08 vs 4.69), and from there K3 @ 16 is strictly
dominated.

47 SMs shows no such tail benefit — its p99 overlaps unpartitioned at every body count. So the
variance being removed at 16 SMs is being removed by the *ceiling*, not by the isolation.

**5. Repeatability degrades once over budget.** The two worst repeat spreads in the sweep are 160k
unpartitioned (10.1%) and 128k K3@47 (9.8%), both in the over-budget regime; inside budget the
median spread is 0.6%. Queue depth is a less stable equilibrium than a pipeline with headroom. Any
future A/B in the over-budget region needs more repeats than one in a healthy one.

## Consequences for the proposed K3 default

`green_context_sm_sweep.md` proposed a table keyed on `(kernel, bodies)` — "at least 47 SMs, scaled
with body count". **The scaling part is now unnecessary.** 47 is flat-out sufficient from 16k to
192k, so the rule collapses to a constant per kernel:

- `off` / `roi` — 16 SMs is genuinely free (that sweep: 0.45–0.52 ms across a 9× SM range)
- `nbody` — 47 SMs, independent of body count

A table with one number per kernel is a much easier thing to defend than a formula fitted to a
surface, and this sweep is the evidence that the simpler thing is correct.

**Implemented 2026-07-28.** The dashboard's K3 slider now starts at the measured default for the
selected kernel, and follows a kernel change — unless the slider has been moved by hand, in which
case that choice wins, because sitting on a value the default disagrees with is the whole point of
a sweep. The aggregator applies the same rule when a caller asks for K3 without naming a split.

Two boundaries worth stating:

- On the T7000's 4-SM grid the measured 47 snaps to **48**. Rounding up past the floor is the safe
  direction; an unrealizable split dies at graph activation rather than failing politely.
- **Only the T7000 changed.** "47 of 188" generalises either as an absolute SM count or as roughly
  a quarter of the device, and on the Spark's 48-SM GB10 those give 47 (unrealizable) and 16 (what
  it already uses) — a 3× disagreement with nothing to break the tie. Hosts without their own
  measurement keep 16. A guess wearing a measured value's clothes is worse than an unchanged
  default, because nobody goes back to re-check it.

The C++ default in `src/knobs/knobs.hpp` is deliberately unchanged at 16: it is compiled once for
every platform, and the right value depends on the GPU as well as the kernel. It now carries a
comment saying so. It only applies to a hand-run app that asks for K3 and names no split.

## Caveats

- **The granularity confound from the earlier sweep is unaddressed.** The driver reports different
  `min_sm_count` / `expected_groups` for different requests, so a partition request varies both SM
  count and how the device groups them. That has not been pinned, and any *precise* model of the
  16 → 47 transition needs it. It does not threaten the findings above, which are about two widely
  separated settings.
- **One antagonist.** Everything here is DA3-BASE @714. The AI side's own SM sensitivity is still
  unmeasured inside budget.
- **One GPU.** 188 SMs on a discrete part. The Spark's GB10 has 48 SMs and realizes 16-SM groups,
  so "47" has no analogue there; that platform needs its own sweep before any of these numbers are
  quoted for it.
- Rows at 160k and 192k for K3 @ 16 SMs are flagged `SHORT` — the pipeline was dropping ~12–13k
  frames per capture and the capture timed out at n≈1380–1965 rather than 2000. p99 is still
  supported at that n; p99.9 was never claimed anywhere.

## Where the demo should sit

64k–96k, unpartitioned or 47 SMs. There the critical path holds its deadline (p99 8.4–12.3 ms
against 16.67 ms) with the antagonist genuinely loaded (AI 10.3–14.2 ms, 62–85% of the frame
period) and zero frames dropped. That is the claim the lab exists to make, and it is the widest
configuration window in which it is true.
