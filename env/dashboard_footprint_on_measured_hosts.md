# What the dashboard costs the machine it is measuring

The lab's premise is that a measured host runs the app and as close to nothing else as possible.
The dashboard reaches into every host over SSH, so it is itself part of "everything else" and has
to be accounted for rather than assumed negligible.

Measured on an IGX Thor T7000, 2026-08-03, with `/usr/bin/time` on the device:

| Operation | Wall | CPU (user+sys) | When it runs |
|---|---|---|---|
| `tail -f` on the metrics file | — | ~0 | continuously, one long-lived process per host |
| `nvidia-smi` status query | 0.03 s | 0.02 s | every 5 s, always |
| `journalctl -n 200` | 0.18 s | 0.06 s | only when Logs is open and refreshed |
| `journalctl -n 2000` | 0.46 s | 0.31 s | same, at the largest window |
| bridge probe (enumeration + `pmc`) | ~10 s | small | once per host bring-up, and on a down→up transition |
| camera probe (`v4l2-ctl`) | ~1 s | small | same |

## Why the averages are the wrong number

`journalctl -n 200` every 5 s is about 1.2% of one core, and at 2000 lines about 6%. Stated as an
average that sounds ignorable, and it would be for a throughput benchmark.

It is not ignorable here. The load arrives as a **burst**: 0.2–0.5 s of CPU and disk I/O, then
nothing, then again. A burst is exactly the shape that produces a tail — the p99 and the max are
what this lab reports, and a periodic 0.2 s of competing I/O lands in them. The mean latency would
barely move while the number anyone actually quotes got worse.

## What follows from that

- **Log auto-refresh is refused while the benchmark driver is capturing.** Not discouraged,
  refused: the checkbox unticks itself and says why, and a benchmark starting while auto-refresh
  is already running turns it off. Those runs are the numbers that end up in a table.
- **Logs are off by default**, closed, and fetched only on demand. Nothing reads a journal unless
  somebody asked to see one.
- **Auto-refresh pauses** when the browser tab is hidden, when the section is closed, and when
  another device's pane is on screen — an interval keeps firing in a background tab, and an SSH
  every 5 s for output nobody can see is pure cost.
- **An unchanged journal writes nothing.** Between runs the log does not move, and re-rendering
  identical text was costing the *browser* a full relayout beside the live charts.
- **Manual Refresh is always allowed.** It is one explicit action by someone who has decided the
  information is worth more than the perturbation, which is a judgement a person can make and a
  timer cannot.

## The one that is always on

The 5-second `nvidia-smi` poll costs ~0.02 s of CPU and runs whether or not anybody is looking. It
predates the log view and is what drives the live GPU utilisation and clock-lock state — including
the UNLOCKED flag that tells you a result is not comparable. It is the smallest of the recurring
costs here by an order of magnitude, but it is not zero, and it is worth knowing about before
attributing a 20 ms spike every 5 seconds to the application.

If a measurement ever needs a genuinely quiet host, stop the dashboard's poller rather than
assuming it is free.
