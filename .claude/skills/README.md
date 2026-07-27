# Determinism Lab skills

Seven skills that take a machine from "just arrived" to "producing defensible measurements".
They are written for an agent working on your behalf, but the commands are equally runnable by
hand.

## The path

```
determinism-lab-onboard         reach it, discover what it can do, build the container image
        ↓
determinism-lab-setup           build the measurement apps on it
        ↓
determinism-lab-build-engines   build the AI-workload engines for its GPU architecture
        ↓
determinism-lab-smoke-test      prove every configuration still measures what it should
        ↓
determinism-lab-dashboard       add it to the live dashboard
        ↓
determinism-lab-benchmark       compare configurations, knobs and platforms honestly

determinism-lab-troubleshoot    ← when any of the above misbehaves
```

Onboarding a machine end to end is roughly: discover (minutes) → image build (long, mostly
unattended) → app build (minutes) → engines (long, unattended) → smoke test (~2 min/host).

## What each one is for

| Skill | Use it when |
|---|---|
| **onboard** | A new machine is joining, or a capability is missing/unexplained |
| **setup** | Apps need building or deploying; a host is running a stale binary |
| **build-engines** | No engine, wrong architecture, or choosing model size for a GPU class |
| **smoke-test** | Before deploying, after any rebuild, after adding a machine |
| **dashboard** | Running the UI, adding a host to it, or a chart is misbehaving |
| **benchmark** | Comparing configurations, quantifying a knob, preparing results |
| **troubleshoot** | Anything is broken and you want the cause rather than a guess |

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
