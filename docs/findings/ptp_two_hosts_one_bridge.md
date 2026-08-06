# Two hosts, one bridge, one PTP domain — the whole story

> **Current measurement note (2026-08-06):** the clock-topology conclusion remains useful, but
> later instrumentation review changed the host-span interpretation. `tf` is an asynchronous
> enqueue boundary, so its two component spans are experimental diagnostics; distributed and
> single-process AI have different entry boundaries. Qualified determinism comparisons use the
> complete same-clock `t2 - t1` Critical Host Path.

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
`FPGA_PTP_OFM=0`, `t0` = 25.8 s since reset.

I first wrote this up as *"the T7000 cannot supply the bridge's clock"*, which Zhijin rightly called
absurd. It is not a property of the T7000. **The bridge has ONE PTP client and it is attached to one
port.** Packet capture, with a clean stable grandmaster on each side:

```
Mini's port,  12 s:   74 pkts from 00:00:5e:00:53:02  (the Mini, master)
                      23 pkts from 00:00:5e:00:53:01  (THE BRIDGE, answering)

T7000's port, 12 s:   42 pkts from 00:00:5e:00:53:03  (the T7000, master)
                       0 pkts from the bridge
```

The bridge answers PTP on the Mini's port and is silent on the T7000's. Consistent with the
register map, which has a single board-level PTP block — `FPGA_PTP_CTRL` 0x104,
`FPGA_PTP_PROFILE` 0x108, `FPGA_PTP_DOMAIN` 0x11C — not one per port.

Cabling on the T7000 is correct and was verified: the HSB (192.168.0.3) routes over
`enP4p3s0f1np1`, which is exactly the interface `ptp4l` runs on, and it is the only SFP port up.

**So whichever host is on the PTP-attached port owns the bridge's clock, and the other host
inherits it.** Today that is the Mini. That is a property of the bridge, not of either host.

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

**Phase 3 — making the T7000 correct.** Three routes, cheapest first:

1. **Swap the cables.** Put the T7000 on the port the bridge does PTP on. It then owns the bridge's
   clock and its photon→memory is correct, exactly as the Mini's is today. Thirty seconds, fully
   reversible, and it also *proves* the port theory: if PTP follows the cable, it is the port; if it
   stays with the Mini, it is something host-side. **This is the test to run next.**
2. **Synchronise the two hosts' system clocks to each other** (chrony peering over the management
   LAN). Then it stops mattering which host owns the bridge clock, because both agree. Bounds the
   error at their mutual offset — sub-0.1 ppm with chrony, versus the 36 ppm seen here.
3. **Ask whether the second port's PTP can be enabled.** The registers exist (0x104 / 0x108 /
   0x11C). If it is a configuration bit rather than a hardware binding, both ports could run PTP.

Not required for the demo either way: one bridge host at a time remains the right operating rule.

A correction worth recording: I also briefly reconfigured the T7000 as a PTP *slave*, on the
mistaken reading that `"LISTENING to MASTER on ANNOUNCE_RECEIPT_TIMEOUT_EXPIRES"` meant it had been
a slave. It does not — that is the normal startup path for a lone master, which hears no better
clock and promotes itself. The bridge does **not** relay PTP between its ports, so the two hosts
are in separate domains and July's per-channel conclusion was right about that much.

## Why the T7000 curve flipped sign and steepened (2026-07-29)

Caused by me, and worth recording so it is not re-diagnosed as a new fault. Restarting the Mini's
`hsb-phc2sys`:

- **stepped** the Mini's PHC back by ~845 ms, so `t1 − t0` on the T7000 went from +685 ms to
  negative; and
- changed the rate from **+36.6 ppm to −236.7 ppm** — 6.5x steeper, opposite sign.

The bridge follows the Mini's clock, so the T7000 inherited both instantly. Before: a slow rise.
After: a fast fall. Restarting a dead clock daemon was right in principle and made this host's
readings worse, because the Mini's PHC needs a −236.7 ppm correction and the T7000 is downstream
of it.

**The real source issue:** the bridge's clock (driven by the Mini) and the T7000's clock disagree
by ~236 ppm in *rate*. Both hosts run `systemd-timesyncd`, which does almost no frequency
discipline. Two candidates, not yet separated:

1. the two hosts' system clocks genuinely differ by that much (timesyncd steps rather than steers);
2. the Mini's NIC PHC needs a 236 ppm correction that is not reflected in the timestamps `ptp4l`
   puts on the wire (a Tegra MGBE driver question).

Against (2): the **Mini itself** measures only +0.655 ppm against the same bridge clock, so the
bridge tracks the Mini's system clock well. That points at (1) — the two hosts' system clocks.

**Fix at source, no cables needed:** proper frequency discipline on both hosts (chrony, peered or
against a common server) instead of `systemd-timesyncd`. That takes host-to-host rate agreement
from ~236 ppm to well under 0.1 ppm. **Do not detrend the statistics to hide it.**

## What this corrects

An earlier July notebook (superseded and no longer shipped) concluded **per-channel clock
domains** from an experiment on the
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

**The host-side observations were not affected by this source/host clock error.** That does not by
itself qualify their event boundaries: the two `tf` components are now experimental diagnostics,
and distributed AI is topology-local. `readout` (`tm − t0`) remains entirely bridge-clock. The
qualified determinism result is the complete same-host-clock `t2 - t1` path.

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
