---
name: determinism-lab-smoke-test
description: Run the Determinism Lab smoke test - launch every (platform x topology x feature) combination and assert each one produces the measurements it should. Use before deploying a change to the devkits, after any source or container-image rebuild, when adding a new machine to the lab, when someone says something "works on one host but not another", when a chart is unexpectedly empty, or when you need evidence that a fix did not break another platform. Also use when asked how the lab is tested or how to add a host to the test matrix.
---

# Smoke-testing the Determinism Lab

Almost every defect this project has had takes the same shape: **a change validated on one
machine, silently wrong on another.** A representative sample:

- an argument that prefix-matched a different option, fatal only when another flag followed it
- stamps present in one capture path's graph and absent in the other
- a model-shape flag hardcoded for one engine type, breaking the one host with the other
- an engine path defaulting to a different GPU's architecture
- a GPU selector that excluded the only GPU on a single-GPU host
- a lookup that matched its own command line, visible only on a headless host

None were subtle once observed. They were invisible because nothing routinely ran the
combinations. That is what this test is for, and it is deliberately dumb: launch, wait, look at
the bytes the app actually wrote, tear down.

## Running it

```bash
cd determinism-lab
python3 scripts/smoke_test.py --list            # show the matrix, run nothing
python3 scripts/smoke_test.py --quick           # the high-yield cases, every host
python3 scripts/smoke_test.py --hosts 2         # one machine
python3 scripts/smoke_test.py                   # everything
```

Budget roughly 25 s per case. The quick set is five cases per host.

Exit status is 0 only if every case passed, so it can gate a deploy.

## What "pass" means

For each case the test asserts the set of spans that **should** carry samples does — and, just
as importantly, that spans which should **not** exist are absent. A run that quietly stops
measuring photon→memory is a regression even though everything still "works", and a run that
reports a measurement the platform cannot physically produce is worse than one that reports
nothing.

It reads the **device's own metrics files** over SSH rather than the dashboard. That is
deliberate: a failure is then never ambiguous between "the app is broken" and "the aggregator is
broken".

Expected spans are derived from **platform capability**, never from a host name:

- `prep`, `compute` — every build stamps these
- `transport` (photon→memory) — only where the sensor bridge supplies a hardware timestamp;
  never on the webcam path
- `ai` — only when the antagonist was requested *and* the machine has an engine

## Adding a machine

**Nothing, if the dashboard already knows about it.** `HOSTS` is derived from
`dashboard/server/platform_profile.py` — one description per machine, two views of it. Add the
machine there and the test matrix picks it up.

That was two hand-written tables overlapping in six fields. A smoke test that disagrees with the
dashboard about which engine or which expander a host uses reports failures the operator cannot
reproduce from the UI, or passes a host the UI cannot start.

The test keeps its own `Host` dataclass, though, because the questions differ: the test asks
"should this platform produce a transport span?", the dashboard asks "what is the SM geometry?".
Collapsing them would make each carry the other's fields.

- `frontend` here is coarser than the dashboard's `source`: `"hsb"` (a sensor bridge exists, so
  expect a `t0`) or `"v4l2"` (no hardware clock, so photon→memory is legitimately absent)
- `has_display`: a *fallback* only. Display presence is probed at run time, because it is not a
  fixed property of a machine — the lab has a control that stops the desktop to free the
  measurement GPU, so a host that had a display an hour ago may legitimately not have one now.
  The launcher drops the viewer flags in that case and measures anyway; the test agrees with it
  rather than calling it a regression
- `bodies` / `ai_size`: **platform-appropriate** workload sizes, not global defaults

If you find yourself wanting to add `if alias == "<something>"` to a check, that is a bug in the
check, not a missing special case — express it as a capability instead.

### Workload sizes are not cosmetic

The N-body default is a discrete-GPU number. On a much weaker GPU it blows the frame budget so
hard that the pipeline queues and **every** span inflates — preparation can go from ~1 ms to
~35 ms purely from queueing. A smoke test using it would fail a perfectly healthy machine, and
worse, teach you to distrust the test.

Size each machine so the pipeline is inside budget in the baseline case. Benchmarking
deliberately *outside* budget is a separate exercise — see `determinism-lab-benchmark`.

## Trusting the test

**A smoke test that passes everything is worse than none.** Before relying on a green run,
confirm it can fail. The cheapest negative control is to point one host at an engine that does
not exist — the app is designed to survive that by disabling the AI branch, so the run stays
otherwise healthy and only the `ai` span should disappear:

```python
import importlib.util
spec = importlib.util.spec_from_file_location("smoke", "scripts/smoke_test.py")
smoke = importlib.util.module_from_spec(spec); spec.loader.exec_module(smoke)

host = smoke.HOSTS[2]
host.env = dict(host.env, ENGINE="/work/models/DOES_NOT_EXIST.engine")
case = [c for c in smoke.CASES if c.name == "load"][0]
ok, detail = smoke.run_case(host, case, settle=75, verbose=False)
print("PASS" if ok else "FAIL", detail)   # expect FAIL: missing spans: ai
```

If that reports a pass, the span assertions are decorative and need fixing before the suite means
anything.

## Reading a failure

The detail string names the shape of the problem:

| Detail | What it means |
|---|---|
| `launch failed rc=...` | The launcher rejected the arguments — read its stderr |
| `no new run file appeared` | The app never started; check the unit's journal |
| `run file has only N records` | It started and died; almost always a crash, check the journal |
| `dead roles: ...` | Distributed roles exited; the named one is where to look |
| `missing spans: ai` | Something ran but produced no AI samples |
| `missing spans: transport` | The bridge stamp is absent — capture or PTP problem |
| `unexpected spans: transport` | A platform reported a measurement it should not have |

Then go to `determinism-lab-troubleshoot`, which maps these onto causes.

## When to run it

- **Before** deploying a change to the devkits — it is faster than debugging on hardware
- **After** any container-image rebuild; the image sits under every measurement
- **After** adding a machine, to confirm its capability description is right
- **After** any change to shared code, on *every* host, not just the one you were testing on

Treat a drop from a previously green matrix as a regression until proven otherwise, even if the
newly-failing case looks unrelated to what you changed. In this project, fixing one thing
routinely reveals a second, older bug that the first was masking — for instance, making a
viewer's data path work for the first time can add enough real load to expose a buffer pool that
was always too shallow.

### A better-than-expected result deserves the same suspicion

The score going *up* without a fix that explains it is evidence about the bench, not about your
change — and it is more dangerous than a failure, because nobody investigates good news.

Verifying the front-end merge, a full run came back 15/15 against a 10/15 baseline whose five
failures were a known PTP topology problem nobody had fixed. Re-running the five host1 cases
**alone** reproduced 0/5 immediately. The full suite had simply happened to run inside a window
where the bridge was disciplined; the earlier cases' bring-up is part of what creates that window,
so running the whole matrix can hide a fault that running one case exposes.

So when a case flips from fail to pass and you did not fix its cause:

```bash
python3 scripts/smoke_test.py --hosts <n> --cases <the ones that changed>
```

A minute, and it tells you whether you fixed something or were lucky. Record which one it was —
a flattering number nobody can reproduce is worse than a failure everybody understands.
