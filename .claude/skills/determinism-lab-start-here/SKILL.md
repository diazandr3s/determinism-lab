---
name: determinism-lab-start-here
description: START HERE for the Determinism Lab - set the repo up on a LAPTOP or spare PC and get the dashboard running. This is the first thing to do and a prerequisite for everything else, because the dashboard holds the device registry. Use whenever someone has just cloned the repo, says "set up determinism-lab", "set it up on my laptop/PC/Mac", "get me started", "how do I run the UI", "where do I begin", or has no dashboard running yet. ALSO use for running, restarting and maintaining the dashboard day to day - a host showing offline or unreachable, a chart empty or lagging or stale, a run rejected for wire version, or questions about how the UI gets its numbers. NOTE this skill is about the WORKSTATION that watches the devices. Building and installing the measurement apps ON a device is determinism-lab-setup, which comes later and must not be used for the laptop.
---

# Start here: the repo and the dashboard, on your laptop

**This is step one for a new lab.** The dashboard holds the device registry, so until it is
running there is nowhere to put a machine. The order is: run this → add the device in
**Settings → Add New Host Device** → `determinism-lab-onboard` → `-setup` → `-build-engines` →
`-smoke-test` → measure. The Quick start in `determinism-lab/README.md` walks it end to end.

Prerequisites are **Python 3.9+ and passwordless SSH to each device**, and nothing else — no pip,
no virtualenv, no node. A demo that will not start because a dependency moved is not a demo.

```bash
ssh-copy-id <user>@<device-ip>     # once per device
ssh <user>@<device-ip> hostname    # must print with no prompt before the UI can reach it
```

The dashboard runs on a **workstation**, not on the devices. Devices only append to local files;
the aggregator reaches out over SSH, tails those files, and serves the UI. That asymmetry is
deliberate — devkits often cannot route back to the workstation, and the measurement host should
not be running a web server while it is being measured.

```
device: app → results/run_<ts>_host<N>.bin (+ .json sidecar)
workstation: aggregator --ssh--> tail -f  →  in-memory windows  →  SSE  →  browser
```

## Start it

```bash
cd determinism-lab/dashboard/server
python3 server.py            # every host in the registry; --hosts 1,2 to watch a subset
# then open http://localhost:8000
```

Stdlib only, no dependencies. To run it detached, `nohup ... &` and keep the log somewhere you
will actually read.

`server.py` is the entry point and only serves. Running `collector.py` directly will tell you so
rather than starting half a dashboard.

| file | job | if it breaks |
|---|---|---|
| `server.py` | routes, SSE, the page | blank page |
| `collector.py` | ssh tail workers, wire decode, windows, statistics | a chart goes empty |
| `control.py` | acts ON a device: start/stop, probe | a camera left held open, an app nobody started |
| `platform_profile.py` | the registry + what each platform IS | wrong geometry, silent K3 no-op |
| `bench.py` | experiment queue and driver | benchmarks only |

The browser side is `web/index.html` (markup only) plus `web/css/dashboard.css` and six files
under `web/js/`, loaded in the order the `<script src>` tags list them. They were split out of one
3200-line file **by line range, not by dependency**, so load order is the order the code was
already in and the shared top-level scope is unchanged — there is no module system and no build
step. **Do not reorder those tags.**

Those were one 1200-line file. They are split by **failure mode**, not by size — knowing which
of those five sentences describes your symptom is most of the diagnosis.

## The two pages

**Hosts** — one tab per device: status, device family, controls, flow diagram, the four charts, and
**Register Experiment** directly beneath them.

App Configuration carries a **Source** row — what is cabled to that machine. It is a dropdown and
a state glyph, and **nothing is typed and nothing is pressed**: the sensor bridge broadcasts its
own address, MAC, serial and camera number, so the dashboard asks it the first time a host comes
up and writes the answer into the registry.

The glyph has four states, and three of them look alike from a distance:

| | |
|---|---|
| ◐ | asking — takes ~10 s, it listens for the bridge's announcement inside the hololink container |
| ✓ | found, and the bridge takes its clock from **this** host, so photon→memory here is a real latency |
| **!** | found, but the bridge's clock comes from somewhere else. The board has one PTP client on one port; a host cabled elsewhere measures its own arrival times against another machine's clock and cannot tell from the numbers. Move this host's cable to the other port |
| ✕ | nothing announced itself — cable out, bridge down, or this machine has no bridge |

If the address changes, the row says **CABLE MOVED** unasked, and the camera follows the address.
That warning only earns its keep by arriving on its own: behind a button it would only ever be
seen by someone already thinking about cabling.

**Simulated** is the third entry, for a machine with nothing plugged into it at all. It has no
detection glyph — there is no hardware to ask — so it shows what it WILL generate instead
(size, rate, transport), with a gear for the two settings that decide it. Uniquely, every timestamp on
that path comes from one clock, so photon→memory there is a real elapsed time with no drift term.
It is never selected automatically.

**USB hosts get the same shape**, because they have the same two questions and neither is
answerable by looking: a UVC camera exposes several `/dev/videoN` with the *same name* and only one
captures, and a mode the camera does not offer is accepted silently — the C615 does 1920×1080 at
30 fps in MJPG and at **5** in YUYV, so the wrong one makes the webcam the slowest stage in a
pipeline that exists to measure the GPU. `!` there means the configured mode is not on offer.

The ⚙ beside it is the manual override — bridge address and camera, or capture device and mode —
for hardware that cannot be reached or a value you know better than detection does. The mode is a
dropdown of what the camera actually reported, not a free-text box.

The panel holds **two kinds of thing**, and the difference decides when each takes effect:

- **Cabling** — bridge address, I2C expander, `/dev/videoN`. Describes the physical wiring. Saved
  to the registry and read from there by the launcher and the smoke test; never overridable by a
  saved experiment, because replaying a run must not dictate what hardware is plugged in.
- **Ingest settings** — transport, capture mode, synthetic resolution. Saved to the registry *as
  this host's default* (so a reload changes nothing) **and** captured when you register an
  experiment (so a point replays as recorded). The launcher reads the captured value first and
  the stored one second.

**Save** commits the default in both cases. An ingest setting also applies to the next Run whether
or not you press it — that is the difference between "for this run" and "how this machine is set
up from now on".

**Register Experiment** lives here rather than on the Experiments page because what you register is
the configuration *staged in the controls above it* — put that button anywhere else and it is no
longer obvious what "this configuration" refers to.

**Experiments** — one table for the whole lab, a row per registered point per repeat and a column
per span, with a **Start Experiment** button that runs every device's queue. A **flashing dot** on
the Experiments button means something is registered and *not running* — i.e. you queued it and
never pressed Start. A queue that is actively running does not light it.

Runs are sequential across devices, one machine at a time. They contend for nothing physical, so
parallel would be faster — but a measurement nobody is watching is a measurement nobody trusts, and
two progress bars advancing at once is how a failed launch on the second machine goes unnoticed.

The aggregator needs passwordless SSH to every host it is given. It spawns one long-lived
`tail` per stream, so if you kill it uncleanly those can be orphaned on the devices — check for
strays after repeated restarts.

## Add a machine

**From the UI: ⚙ Settings → Add New Host Device**, which is the first thing in the drawer. Give an
IP (or ssh alias), a name, and pick a device family — or **Other**, which asks the machine what it
is. It is written to `env/registry.json`, which is gitignored because it holds addresses.

Below it, **Host Devices** lists what is registered: type, address, name, Rename and Remove.
Identity only. **What is CABLED to a device is not edited here** — that lives on the Hosts page, in
the Source row, next to the detection that answers most of it for you. Two editors for one value
drift apart, and the one beside the evidence is the one to keep.

A newly added device gets a tab, but its pane shows **"New host device. Please set up using
agents."** instead of controls. That is deliberate: nothing has been built on it, so every button
would fail. Bringing a device up is a dozen steps across `determinism-lab-setup`,
`determinism-lab-build-engines` and the PTP bring-up — the expectation is that you onboard here
and then set it up with agents.

`setup_complete` flips to true **by itself** the first time real records arrive from that host.
Data is the proof: a run file with a sidecar means the source synced, cmake configured, the
binaries built and (on a bridge host) PTP converged. Nobody has to remember to tick a box, which
is the only way that flag stays honest.

*(A registry written before this flag existed has no such key; those hosts are treated as set up,
because they were working — that is why they were in the file.)*

## Add a PLATFORM the lab has never seen

Different job, and it is a code change. **One entry in `dashboard/server/platform_profile.py`
FAMILIES.** That is the whole edit, for the whole
lab: the browser is *told* the machine's geometry (so `index.html` carries no per-host table at
all), and `scripts/smoke_test.py` derives its test matrix from the same entry.

| Field | Holds | Needed when |
|---|---|---|
| `alias` | ssh alias (the IP belongs in `~/.ssh/config`, not here) | always |
| `device_family` | e.g. `IGX Thor T7000` — shown in the UI | always |
| `source` | front-end, if not the sensor bridge | webcam hosts |
| `engines` | **architecture-specific** engine paths, keyed by model | any host running the AI workload |
| `hsb_ip` / `expander` | bridge IP + expander configuration | sensor-bridge hosts |
| `greenctx` | realizable SM geometry: total / step / min / default | hosts where K3 is used |
| `nbody_critical_sms` | **measured** SM floor for N-Body | only where it has been swept |
| `nvsmi_index` | nvidia-smi index of the measured GPU | multi-GPU hosts |

This used to be seven tables here plus three more in `index.html` — ten, in two languages, for
one machine. Two of them had to agree across that boundary and nothing checked it, which is
exactly how the Mini went missing from the green-context table and **K3 became a silent no-op on
that host**: the app fell back to a compiled default that did not fit a 20-SM iGPU, logged
`skipping green context`, and carried on with the knob showing as enabled.

Three of these bite if you get them wrong:

- **`nbody_critical_sms` is measured, not derived.** Do not extrapolate it to a new host. "47 of
  188" generalises either as an absolute count or as a quarter of the device, and on a 48-SM GB10
  those disagree by 3x. Leave it `None` until that host has its own sweep; a guess wearing a
  measured value's clothes is worse than an unchanged default, because nobody re-checks it.
- **`engines`** — engines are architecture-specific. Pointing a host at another machine's
  engine makes the AI workload refuse to start. There is no sensible shared default. It is a map
  per host, keyed by model (`DA3-SMALL`, `DA3-BASE`), because the UI lets you switch antagonist
  model at runtime — every host should carry both so the comparison stays like for like. The AI
  Workload control is a single dropdown whose first entry is `OFF`, so "no antagonist" and
  "which antagonist" are one choice rather than two.
- **`expander`** — the value differs per camera. With the wrong one everything
  looks healthy (link up, PTP converged, receiver started) and then **no frames arrive, silently**.
  If a bridge host produces nothing and logs nothing, check this first.

Restart the aggregator after editing; these are read at startup.

**Capability is probed, not tabulated.** Whether a machine can run the distributed topology is
answered by the host (does the binary exist?), folded into the status poll the aggregator
already makes. Static per-host capability tables in the UI exist only to cover the moment before
the first probe lands. If you are tempted to add a machine to such a table, check first whether
the host could answer the question directly -- a stale table is the most common reason a control
is greyed out on a machine that supports the feature perfectly well.

## The four rows

Same four spans as everywhere else — see `determinism-lab-benchmark` for what they mean and how
to interpret them. What is dashboard-specific:

- A row is **greyed out** when the measurement cannot exist on that machine, not merely when it
  has no data yet. Photon→memory is unavailable on the webcam path because there is no hardware
  timestamp; that is a fact about the platform, not a missing number.
- Availability is derived from the **source the run actually reported**, not from a static
  per-host assumption — so a machine that changes front-end starts reporting the new one
  automatically.
- The AI row is empty whenever the antagonist is not running, which includes "this machine has
  no engine". Check the launch log before treating it as a bug.

## Things that look like dashboard bugs but are not

**Host shows `offline` while the app is clearly running.** The aggregator replays a run file from
the beginning when it (re)attaches, so right after a restart it can be showing older samples
while it catches up. Give it a moment. `reachable` tells you whether SSH works, which is a
different question from whether a run is live.

**A run is rejected.** If the app was rebuilt with a different record layout, the aggregator
refuses the run rather than plotting nonsense, and says so on stdout with the version it
expected. The fix is to rebuild the app on that device — a stale binary is the usual cause.

**Charts show data that never advances.** Almost always a stale binary or a stale file being
replayed. Confirm the device is writing: the newest `results/run_*.bin` should be growing at
roughly 64 bytes per frame (wire v3).

**One chart advances in visible steps while the others are smooth.** The streams are tailed
independently; a stream whose `tail` fell back to polling advances in bursts. Same data, worse
cadence — the fix is in how that tail is started, not in the app.

## Controls

**Run** and **Stop**, on their own row under the status line. One label, always "Run": it runs the
pipeline with whatever is currently staged, whether or not something is already running, so
"Restart" was never quite what it did. Change a control mid-run and the line below reads *pending
changes — click Run again to run with changes applied*.

Pressing Run while a host is live is a **warm** restart — it skips the sensor-bridge reset and PTP
re-convergence, which saves a lot of time but assumes the bridge is already up. Stop first, then
Run, after power-cycling a bridge.

Everything about the pipeline is **staged**: kernel, body count, AI resolution, viewers, knobs,
topology, and the ingest settings in the Source row's ⚙ (transport, capture resolution). Nothing
happens until you press Run, and what is staged is exactly what **Register Experiment** captures.

Staged does **not** mean unsaved — those are two separate things and merging them causes real
confusion. Every ingest setting is *also* stored per host: a machine remembers the front-end it is
on, the transport it was left on, and its capture resolution, so a page reload changes nothing and
Save in the ⚙ is what commits a new default. What makes a setting sweepable is not where it is
kept, it is that **registering an experiment captures it** — the launcher then reads the captured
value first and the stored one second. Stored value = this host's default; captured value = what
that point replays with, **source included**. A synthetic point measures synthetic frames even if
the host has since been re-cabled to a sensor bridge.

The exceptions apply immediately, because they are **host** state rather than pipeline
configuration: the Graphics toggle, and the cabling in the ⚙ (bridge address, camera port,
`/dev/videoN`). That distinction is worth knowing before concluding a control "did nothing" —
or before assuming one took effect.

## Registered experiments and the benchmark driver

The charts show what a machine is doing now. The **Benchmark** section answers the other question
— what a configuration measures, reproducibly, so it can go in a table next to another one.

- **Register** (Hosts page) adds the configuration currently *staged in the controls* — not what is
  running — to that host's queue, with a label, a repeat count and a sample target. The host tab
  shows only a count: the queue itself lives on the Experiments page, because listing it per host
  meant four lists for one matrix and no way to see the run order. Registering never disturbs a run
  in progress, and the queue is persisted, so it survives an aggregator restart.
- **Registered Experiments** (Experiments page) is that queue, for the whole lab, in the order the
  driver will take it. Label, repeats and samples are editable in place — changing your mind about
  them is not changing the experiment, since none of them affect *what* is measured. The
  configuration is shown but not editable: it was captured from the controls at registration, and
  that is the only guarantee the queue makes. Editing is refused while a run is active.
- **Start Experiment** sits in that section's header, because it acts on that list. Each point is
  launched, given a settle window, then sampled to its target, and the **Results** table below
  fills in as each one finishes.

Two decisions inside that loop are worth knowing, because they are what make the rows comparable:

**Every measured point is a warm restart, including the first.** If the app is not already up, the
driver does one cold start and throws it away. Otherwise point 1 would be paying an FPGA reset and
PTP re-convergence that no other point pays, and would be the odd row in its own table.

**A capture is bound to a run id.** If the run changes underneath it — someone hits Restart, or a
launch lands late — that sample set is discarded rather than half-filled with two runs' data.

Every row carries its full config, its source and GPU, and the **clock-lock state at the time it
was taken**, because by the time anyone reads the table the machine has moved on. Rows taken on an
unlocked GPU are flagged `UNLOCKED` and are not comparable with locked ones; rows that never
reached their sample target are flagged `SHORT`, which usually means the pipeline was dropping
frames because it was over budget.

The table has a tab per measurement plus a summary, and exports to CSV or JSON. Results are also
written to `results/benchmarks/` on the machine running the aggregator as they are collected — a
measurement that exists only in a browser tab is one refresh away from needing to be re-run.

Sampling policy lives in `dashboard/server/bench.py`, with the reasoning next to each number.
Defaults: 2000 samples (twice what p99 needs, deliberately not enough for p99.9, which is why
none is reported) and a 10 s settle. See `determinism-lab-benchmark` for how to interpret any of
it.

## Adding a measurement or a chart

The record layout is defined once in `src/common/metrics_wire.hpp` and mirrored in
`dashboard/server/metrics_wire.py`. Change both together and bump the version — the aggregator's
rejection of mismatched runs is what stops a layout change from silently producing garbage
charts.
