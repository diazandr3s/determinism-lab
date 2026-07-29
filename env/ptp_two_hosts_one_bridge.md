# Two hosts, one bridge, one PTP domain — the whole story

Written 2026-07-29 02:30. **This is the authoritative document on the photon→memory saga.** It
supersedes `hsb_transport_power_cycle.md`, `clock_drift_not_bridge_backlog.md` and parts of
`ptp_locked_but_timestamps_drift.md` and `two_masters_one_counter.md`, all of which contain
conclusions that were wrong or incomplete.

## The short version

`photon→memory` on the T7000 grew without bound — 300 ms, 685 ms, still climbing. Five diagnoses
were wrong. The answer came from Zhijin asking a question about the **topology** rather than the
data:

> "I connect my HSB's 2 output cables to 2 different devices. T7000 and Mini are not synched. So if
> HSB is governed by ONE PTP disciplined host clock, which one does it choose?"

**The bridge has one clock, and the two hosts are in one PTP domain. BMCA elected the Mini's
`ptp4l` as grandmaster for both. So the bridge stamped every frame from the MINI's clock, and the
T7000 — a different machine, correctly disciplined, never touched — measured its own arrival times
against the Mini's clock.** The Mini's `phc2sys` had died, so that clock was free-running.

The frames were never late. Only the labels were.

## Evidence

**1. The rate matched the Mini's clock error, twice, with nothing changed on the T7000.**

| Mini's clock state | T7000's photon→memory drift |
|---|---|
| `phc2sys` dead, PHC free-running at **+36.65 ppm** | **+36.6 ppm** |
| `phc2sys` restarted, applying **−236.7 ppm** | **−236 ppm** |

Correcting the Mini's clock changed the T7000's reading within seconds. Causal, not correlational.

**2. Stop the Mini's `ptp4l` and the bridge loses time entirely.**

With the Mini's master down and the T7000's `ptp4l` still running as grandmaster on its own data
port (`enP4p3s0f1np1`, `phc2sys` locked to ±1 ns):

```
ptp_synchronize timed out; PTP_SYNC_STAT=0x0
FPGA_PTP_OFM = 0
t0 = 25,810,305,844 ns  (25.8 s -- a counter since reset, not a wall clock)
```

The bridge takes **no** PTP from the T7000's port. The T7000 cannot supply the bridge's time.

**3. The T7000's `ptp4l` only became grandmaster once the Mini's went away.**

```
[401025] port 1 (enP4p3s0f1np1): LISTENING to MASTER on ANNOUNCE_RECEIPT_TIMEOUT_EXPIRES
[401025] port 1 (enP4p3s0f1np1): assuming the grand master role
```

It had been a *slave* until then. Two hosts on separate cables ended up in **one PTP domain** —
consistent with the bridge relaying PTP between its ports — and BMCA picked one winner.

**4. The frames themselves were always on time.** Stepping the sensor's digital gain and watching
`roi_mean`, a real change reaches host memory in **29.7 ms (1.8 frames)** while the timestamps
implied 690 ms. Nothing was ever buffered.

**5. `metadata_s − timestamp_s` stayed fixed at 15.848 ms throughout**, in every condition —
including when the bridge had no PTP at all. Both stamps come from the same counter, so they agree
with each other regardless of whether that counter agrees with anything else.

## Validated one host at a time (Zhijin's method)

**Phase 1 — T7000 alone (Mini's PTP stopped).** The bridge lost time entirely: `PTP_SYNC_STAT=0x0`,
`FPGA_PTP_OFM=0`, `t0` = 25.8 s since reset. **The T7000 cannot supply the bridge's clock.** It
cannot be fixed in isolation.

**Phase 2 — Mini alone (its PTP restored and made persistent).** Correct, immediately:

```
PTP converged.
t1 - t0        15.961 -> 16.388 ms over 11 min
drift rate     +0.655 ppm      (was +36.6 ppm)
```

**16.4 ms is the physically correct answer** — readout 15.85 ms plus ~0.5 ms transmit — and it is
what Zhijin predicted from the arithmetic on day one, when he pointed out that a span containing a
16 ms readout cannot itself be 12 ms.

Drift is **56× better** and still improving; the servo was mid-convergence after correcting an
845 ms step (offset range −0.8 to +1.8 ms across the window, trending down). Expect it to settle
further. 0.655 ppm is 57 ms/day, versus 3 s/day before.

**Phase 3 — both hosts at once.** Not attempted. On the evidence it cannot be made correct for the
T7000 by host configuration alone: the bridge takes PTP only from the Mini's port, so the T7000
will always measure its own arrivals against the Mini's clock. The only route is to synchronise the
two hosts to each other (chrony peering over the management LAN), which reduces the error to their
mutual offset rather than eliminating it. Worth trying; not required for the demo, since the lab
should run one bridge host at a time regardless.

## What this corrects

`ptp/FINDINGS.md` (July) concluded **per-channel clock domains** from an experiment on the
per-channel PTP *status registers*. Those are per-channel. The **clock that stamps frame metadata
is not** — it is board-level and follows whichever master wins BMCA. The July conclusion was right
about what it measured and wrong about what it implied.

## Consequences for how the lab is run

**Run one bridge host at a time.** With both mastering, one of them is measuring against the
other's clock and does not know it. Zhijin's rule, and it is the correct one:

> work on only 1 unit at once — don't have 2 host clocks working together, it's just not right.

**`photon→memory` is only trustworthy when the host being measured is the one supplying the
bridge's time.** Today that is the Mini. On the T7000 it currently cannot be, because the bridge
does not accept PTP from that port.

**Everything else was never affected.** Frame preparation, critical compute and AI workload are
differences between two host stamps in one clock domain. `readout` (`tm − t0`) is stamped entirely
by the bridge. All four were correct throughout, in every condition above. **The determinism
results the lab exists to produce were never in question.**

## Open, and worth taking to the sensor-bridge team

1. **Does the HSB relay PTP between its two SFP+ ports?** The evidence says yes: two hosts on
   physically separate cables formed one BMCA domain. If so, attaching two independent
   grandmasters is a configuration the design may not intend, and it should probably be documented
   as unsupported.
2. **Why does the bridge not accept PTP from the T7000's port when it is the only master?**
   `SYNC_STAT=0x0`, `OFM=0`, `ptp_synchronize` times out, while the same daemon on the Mini's port
   works. Cabling, port asymmetry, or configuration — unknown.
3. **Which port's master disciplines the frame-timestamp counter, by design?**

None of this is a "bridge is buffering" bug. The 36 ppm was our own undisciplined clock; the
topology is what let it reach another machine.

## Our own bugs found along the way

- **`phc2sys` and `ptp4l` ran as transient `systemd-run` units** — no `Restart`, no boot
  persistence. Pulling the HSB cable from the Mini re-created `/dev/ptp5`; `phc2sys` died on a
  stale handle and never came back. Root cause of the whole episode. Fixed:
  `scripts/install_ptp_service.sh` installs real units with `Restart=always`.
- **The app treated `FPGA_PTP_OFM == 0` as "locked to within 0 ns"** when it actually means *no
  PTP at all*, and started anyway against a free-running counter. A genuinely locked servo dithers
  around zero; it does not sit on it. Fixed: zero is now rejected.
- **The PTP monitor thread could throw and kill the app** (`hololink::TimeoutError` from
  `read_uint32` when the other host was configuring the bridge). A diagnostic must never take down
  the measurement. Fixed: caught, logs `NaN`, continues.
- **`transport_soak.py` reported stale data as measurement** when the run file stopped growing,
  producing a convincing "plateau" that was the same 2000 records re-summarised for an hour. Fixed:
  refuses to sample a file that has not grown.
- **`clock_ratio.py` read garbage after the v2→v3 wire bump** — a 56-byte stride over 64-byte
  records. Fixed, and it no longer asserts a cause it cannot measure.

## Method note

Six attempts. The first five all reasoned from `t1 − t0` alone, and `t1 − t0` cannot distinguish
buffering from clock drift from a bad time source — a growth *rate* is not a *cause*. What
actually worked:

- **sample a second, independent signal on the same timeline** (`FPGA_PTP_OFM` during the run);
- **measure the physical quantity instead of the instrument** (step the gain, watch the pixels)
  when the instrument itself is the suspect;
- and above all, **question the rig, not just the signal**. The answer was in the topology, and no
  amount of staring at the data would have produced it.
