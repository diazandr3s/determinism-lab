# It was the Mini's dead phc2sys all along. Zhijin called it.

> **SUPERSEDED — read [`ptp_two_hosts_one_bridge.md`](ptp_two_hosts_one_bridge.md) instead.**
>
> This document used to open with "this supersedes every previous explanation", and then it was
> itself superseded a little over an hour later. The cause named below is real but is only half
> the story: it explains why the bridge's clock was wrong on one particular night, not why one
> bridge cabled to two hosts puts both of them in a single PTP domain in the first place.
>
> Kept because the *evidence* is good — the packet capture and the ppm figures are what finally
> closed the question — and because a chain of five documents that each claimed to be the last
> word is itself the finding. See [`README.md`](README.md) for the reading order.

Measured 2026-07-29 01:20. There is very likely no sensor-bridge defect here at all.

## Zhijin's question

> "I connect my HSB's 2 output cables to 2 different devices — one T7000 and one Mini. T7000 and
> Mini are not synched. So if HSB is governed by ONE PTP disciplined host clock, which one does it
> choose?"

## The measurement

Each host's NIC hardware clock (PHC), compared against its own system clock, twice, 300 s apart:

```
mini   PHC drifts  +36.65 ppm    offset 834,756,383 -> 845,755,914 ns
t7000  PHC drifts   -0.00 ppm    offset -1 -> -10 ns
```

The T7000's photon→memory drifts at **+36.6 ppm**. The Mini's free-running PHC drifts at
**+36.65 ppm**. Three significant figures. That is not a coincidence.

## The chain

1. The Mini's `hsb-phc2sys` **died at 12:02 today** — `ioctl PTP_SYS_OFFSET: No such device`, after
   `/dev/ptp5` was re-created by an interface reset. `systemd-run --collect` units have no
   `Restart` policy, so it never came back.
2. With nothing disciplining it, the Mini's NIC PHC **free-runs at its crystal's natural error:
   +36.65 ppm.** Its offset from real time is already **834 ms** and growing.
3. The Mini's `hsb-ptp4l` is **still running as a PTP master**, publishing that free-running clock
   to the bridge. It does not need the Mini's *app* to be running — only the daemon.
4. The bridge's frame-timestamp counter follows **that** master, and stamps `timestamp_s/ns` and
   `metadata_s/ns` from it.
5. The T7000 stamps arrival (`t1`) from its own correctly-disciplined clock (PHC locked to −1 ns).
6. `t1 − t0` therefore drifts at exactly the Mini's crystal error. **36.6 ppm.**

## What this corrects

An earlier July notebook (superseded and no longer shipped) concluded **per-channel clock
domains**, because stopping
the Mini's `ptp4l` dropped only the Mini's channel status while the T7000's stayed locked. That is
true of the per-channel *PTP status registers*. It is evidently **not** true of the counter that
stamps frame metadata, which appears to be board-level and to follow one master for both ports.

Two hosts, unsynchronised, both acting as grandmaster to one board, is a topology the design may
simply not anticipate.

## Every earlier observation, explained

| observation | why |
|---|---|
| PTP servo offset 1–4 ns while `t1−t0` grows | the servo tracks *its* master perfectly; that master is just wrong |
| a power cycle fixes it | resets the counter and re-locks it |
| a soft reset does not | does not reset the counter |
| rate varied 0.04 → 36 ppm across runs | depends on which host last reset the bridge, and on whether the Mini's phc2sys was alive at the time (it died at 12:02) |
| one run drifted *negative* | the two hosts' crystals on either side of each other |
| the frames are on time (30 ms, pixel-probed) | nothing was ever late; only the stamp was |
| `metadata_s − timestamp_s` fixed at 15.848 ms | both stamps read from that one counter, so they agree with each other |

## The fix is ours

Restart the Mini's `hsb-phc2sys`, and give both hosts' PTP units `Restart=always` plus boot
persistence — the same treatment the GPU clock locks got. A clock-discipline daemon that dies
silently and never returns is the root cause of all of it.

**Confirmation test, which is also the fix:** restart `hsb-phc2sys` on the Mini and watch the
T7000's photon→memory drift go to zero without touching the T7000 at all. If it does, this is
closed.

## What, if anything, to tell the bridge team

Not a bug report. At most a question worth asking:

> With two hosts attached to one HSB, each running `ptp4l` as grandmaster on its own port, which
> master disciplines the frame-timestamp counter? We see per-channel PTP status registers behave
> independently, but the frame timestamps on **one** port following the **other** port's master.
> Is a single counter shared across both ports by design?

That is useful for them and true. The 36 ppm drift itself was our own undisciplined clock.

## Method note

Five wrong conclusions preceded this, and the sixth came from Zhijin asking a question about the
*topology* rather than the data — noticing that two unsynchronised masters on one board is an odd
thing to have built. No amount of staring at `t1 − t0` would have produced it. Worth remembering
that when a measurement will not resolve, the assumption to question may be about the rig, not the
signal.
