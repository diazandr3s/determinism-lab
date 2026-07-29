# Determinism Lab skills

Seven skills that take a machine from "just arrived" to "producing defensible measurements".
They are written for an agent working on your behalf, but the commands are equally runnable by
hand.

## The path

**Run all of this from a laptop or a spare PC, reaching the device over SSH — never from a
session on the machine being measured.** A compile, or an agent, on the measured host perturbs
the very numbers the lab exists to produce.

```
determinism-lab-start-here      ON YOUR LAPTOP: set up the repo, run the dashboard.
        ↓                       Nothing can precede it — the dashboard holds the registry.
   Settings → Add New Host Device        (in the UI, or the agent POSTs to /hosts)
        ↓
determinism-lab-onboard         reach the device, discover what it can do, build its image
        ↓
determinism-lab-setup           build the measurement apps ON that device
        ↓
determinism-lab-build-engines   build the AI-workload engines for its GPU architecture
        ↓
determinism-lab-smoke-test      prove every configuration still measures what it should
        ↓
determinism-lab-benchmark       compare configurations, knobs and platforms honestly

determinism-lab-troubleshoot    ← when any of the above misbehaves. Deliberately NOT in the
                                  chain: it is what you reach for when the chain broke, so it
                                  must be usable from any state.
```

The dashboard used to sit sixth here. That stopped being true when the device registry moved into
it: a machine brought up without it is a machine that never appears in the UI.

Bringing a device up end to end is roughly: discover (minutes) → image build (long, mostly
unattended) → app build (minutes) → engines (long, unattended) → smoke test (~2 min/host).

## What each one is for

| Skill | Use it when |
|---|---|
| **start-here** | First time, or any day you need the dashboard running or misbehaving |
| **onboard** | A new machine is joining, or a capability is missing/unexplained |
| **setup** | Apps need building or deploying **to a device**; a host runs a stale binary |
| **build-engines** | No engine, wrong architecture, or choosing model size for a GPU class |
| **smoke-test** | Before deploying, after any rebuild, after adding a machine |
| **benchmark** | Comparing configurations, quantifying a knob, preparing results |
| **troubleshoot** | Anything is broken and you want the cause rather than a guess |

Note **start-here** and **setup** are easy to confuse and the distinction matters: `start-here`
is your *laptop*, `setup` is a *device*. Their descriptions say so explicitly, because a
first-time "install determinism-lab for me" otherwise lands on the device-build skill and starts
rsyncing to a machine that has not been registered yet.

## Design notes

**Discovery over assumption.** No skill hardcodes a hostname, IP, MAC or platform lookup table.
Machines are described by *capability* — front-end, GPUs, display, RT kernel — because that is
what actually decides behaviour, and because two machines with the same product name routinely
differ.

**Availability is a build question; selection is a runtime one.** Conflating the two is the
single most common source of "this platform does not support X" in this project, and it is
usually untrue: the capability was compiled out by a probe that ran in the wrong place.

**The measurement spine is platform-independent by construction.** Only the capture path differs
between machines. If you find yourself wanting to special-case a kernel, a knob, a stamp or a
chart per platform, that is a signal something belongs in the capture layer instead.

**These skills encode failures that were expensive to find.** The troubleshoot tables are not
hypothetical — each row is a bug that cost real debugging time, most of them invisible on the
machine they were written on and only reproducible on a platform with a different capability
set. That is also why the smoke test exists.
