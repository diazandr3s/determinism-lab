---
name: determinism-lab-onboard
description: Onboard a NEW machine to the Determinism Lab - reach it over SSH, discover what the platform can actually do (GPUs, RDMA, CoE, sensor bridge, display), and build the hololink container image with the right capabilities compiled in. Use this whenever someone is adding a device to the lab, setting up a fresh devkit or workstation, says a machine "isn't supported" or "has no RoCE/CoE", asks why a capability is missing on one box but present on another, or needs to rebuild the container image after changing hardware. Also use it when a new platform (x86, a different Jetson/IGX/DGX variant) is being brought in for the first time.
---

# Onboarding a machine to the Determinism Lab

The Determinism Lab measures four latency spans on a sensor→compute path while an AI model
loads the same GPU. Any Linux machine with an NVIDIA GPU can join. What differs between
machines is only how pixels get in — the *capture path* — and that is what onboarding
establishes.

Work in this order. Each step's output decides the next one, so resist the urge to skip ahead
to building.

**Run this from a laptop or workstation, reaching the device over SSH — not from a session on
the device itself.** The image build runs there, but everything that decides what to build lives
on the workstation: the source tree that gets rsynced out (one-way, so an edit made on the device
is silently reverted by the next sync), the dashboard, the registry, and these skills. A devkit
is also frequently headless or remote, and a compile on a host that is measuring inflates that
host's own latency.

## 0. Which machine, and is the dashboard holding it?

**The prompt wins.** If the request names an address — "set up 10.21.11.106", "onboard
igx-thor-t5000 at 10.0.0.7" — that is the machine, and any family named with it is the
operator's call. Do not go looking in the registry for what to work on; look there only to find
out whether it is already known.

Only when no address was given does the registry answer "what needs onboarding":

```bash
python3 - <<'PY'
import sys; sys.path.insert(0, "determinism-lab/dashboard/server")
import platform_profile as pp
for h in pp.load_registry():
    print(f"  {h.host_id}  {h.name:12} {h.alias:24} {h.family or '(unrecognised)':22} "
          f"setup_complete={h.setup_complete}")
PY
```

Either way the order does not change: **the dashboard first, then the device.** It holds the
registry, so a machine onboarded without it is a machine that never appears in the UI — and you
find that out after an hour of building rather than in the first minute.

### If the address came from the prompt and is not registered

Start the dashboard if it is not up (`cd determinism-lab/dashboard/server && python3 server.py`),
then register the machine before touching it:

```bash
curl -s -X POST http://localhost:8000/hosts \
  -d '{"op":"add","alias":"<ip-or-alias>","name":"<short name>","family":"<slug-or-auto>"}'
```

`family` is a slug from `FAMILIES` (`igx-thor-t7000`, `igx-thor-t5000`, `dgx-spark`) when the
prompt named one — that is trusted and needs no probe, so a box that is powered off can still be
registered as what the operator says it is. Use `"auto"` when they did not: the dashboard asks the
machine over SSH. Anything it cannot place is registered as unrecognised, which is a legitimate
state (K3 off, conservative sizing), not a failure to fix.

Note the returned `host_id`. Everything downstream uses it — `--host-id`, run filenames, and the
wire record's host byte.

Do **not** set `setup_complete` by hand. It flips on its own the first time the machine produces
records, and that is the only version of the flag that stays honest: data is the proof that the
source synced, cmake configured, the binaries built and — on a bridge host — PTP converged.

## 1. Reach the machine

You need passwordless SSH and passwordless `sudo` (the launcher uses `systemd-run` and
`docker`). Verify both before anything else — half the confusing failures later are really
"the second SSH hop needed a password".

```bash
ssh <host> 'echo ok && sudo -n true && echo sudo-ok && docker ps >/dev/null && echo docker-ok'
```

If `docker` needs sudo, add the user to the `docker` group. If sudo prompts, add a NOPASSWD
rule. Do not work around these later with interactive prompts — the launcher runs detached and
cannot answer them.

## 1b. Software prerequisites — check every one, install none

`discover_platform.sh` reports these in its **software prerequisites** block. Read them before
building anything: each failure below lands far from its cause, which is what makes them worth a
deliberate check rather than discovery-by-crash.

| Requirement | Why | Symptom if missing |
|---|---|---|
| NVIDIA driver, recent enough for the container's CUDA | The image ships its own CUDA runtime; the driver must be **at least** as new | A CUDA error inside the app, saying nothing about the driver |
| `nvidia-container-toolkit` registered as a Docker runtime | Everything runs `docker run --runtime=nvidia` | `could not select device driver "nvidia"` — the most common blocker on a fresh machine |
| Docker, user in the `docker` group | The launcher runs detached and cannot answer a sudo prompt | Hangs or permission errors from a run nobody can see |
| Passwordless `sudo` | `systemd-run` for the app unit, `pmc` for PTP checks | Same |
| Python 3 on the device | The probes and the engine scripts | Probe returns nothing |
| ~40 GB free | Image plus TensorRT engines | A half-built image that still lists in `docker images` |
| `v4l-utils` — USB hosts only | Identifying which `/dev/videoN` actually captures | The camera probe cannot enumerate modes |

**Report and stop; do not install, upgrade or reconfigure.** This is a bench machine, and every
item above is somebody's decision:

- A **driver upgrade** can require a reboot, can break a working container image, and on a devkit
  can mean re-flashing. Never do it unprompted. Say which version is present, which is needed,
  and let the user decide.
- Installing the container toolkit, adding a `docker` group membership or writing a NOPASSWD sudo
  rule all change the machine's security posture. Propose the exact command; let the user run it
  or approve it.
- The one exception is anything **inside** the container image, which is ours and rebuildable.

If a prerequisite is missing, that is a finding to hand back — not a task to complete on the way
past.

## 2. Discover the platform

**Never assume from the model name.** Two machines with the same marketing name can differ in
what their image supports. Run `scripts/discover_platform.sh` from this skill:

```bash
scp .claude/skills/determinism-lab-onboard/scripts/discover_platform.sh <host>:/tmp/
ssh <host> 'bash /tmp/discover_platform.sh'
```

It reports, and you should read every line:

| Fact | Why it decides something |
|---|---|
| Product name, Tegra vs x86 | Selects `--igpu` / `--dgpu` for the image build |
| GPUs + which are integrated | Integrated vs discrete changes engine target and green-context granularity |
| `/sys/class/infiniband` non-empty | Whether RoCE can be *built* (see the trap below) |
| `libibverbs` present | Same |
| `tegra_capture_coe` + `/dev/coe-chan-*` | Whether CoE is possible at all |
| NIC that routes to the sensor bridge | The interface CoE binds to; also tells you the bridge is reachable |
| X socket in `/tmp/.X11-unix` | Whether the Holoviz viewers can run, or the host is headless |
| `/dev/video*` present | Whether a USB camera is attached — see the capture-path ladder below |
| Sensor bridge announcing | Whether a bridge is actually on the cable. Needs the image, so it is `cannot tell yet` on a first pass |
| RT kernel (`PREEMPT_RT` in `uname -v`) | Whether knob K1 does anything or degrades to plain pinning |

Record the answers. They become the machine's entry in the smoke test and the dashboard.

## 3. Choose the capture path — by probing, not by asking

`discover_platform.sh` answers this directly, in its **capture sources present right now** block.
Work down the ladder and take the first that applies:

```
sensor bridge: ANNOUNCING at <ip>   ->  roce      (the bridge is really there, on this port)
usb camera:    nodes /dev/videoN    ->  v4l2      (a camera is really attached)
neither                             ->  sim       (nothing is attached; measure the machine)
```

Three rules about that ladder, each of which has cost time here:

- **"Announcing" is the test for a bridge, not "an RDMA NIC exists."** They are independent. A
  machine can have a ConnectX with nothing on the other end, and a machine with no RDMA NIC at all
  can still take the same bridge over UDP sockets. Only enumeration answers "is a bridge on this
  cable", and it needs the image, so the honest answer before the image build is *"cannot tell
  yet"* — re-run the probe afterwards rather than assuming.
- **A `/dev/videoN` is not necessarily a camera you can capture from.** A UVC device exposes
  several nodes with the same name and only one enumerates formats. Report what you found and let
  the dashboard's own camera probe pick the node; do not hand-pick one.
- **Recommend, never silently select.** Tell the user what you found and which front-end follows
  from it, and let them confirm — especially when falling back to `sim`. A host that quietly
  measured manufactured frames instead of its sensor would produce numbers that look entirely
  real, which is why nothing in this system picks `sim` on its own.

Set the choice in the dashboard: **Hosts → the device's tab → App Configuration → Source**. The ⚙
beside it holds that front-end's own settings, and the Home page's *Set Up New Host Device* card
has the agent prompts.

Falling back to `sim` is not a consolation prize. It is the normal state of a devkit on a desk,
and it exercises the measurement spine, the kernels, the knobs and the benchmark driver
identically — everything except the sensor is genuinely under test. Switch later by changing one
field.

### DESIGN CHOICE: one link, one camera

**This lab measures a single sensor over a single 10 GbE link, and that is deliberate.** State it
when someone asks why the second camera is idle, because the answer is "on purpose", not "broken".

The HSB carries a stereo pair and exposes two SFP+ ports. We use camera 0 on one port. Why:

- **The subject is one latency-critical path.** Adding a second stream doubles ingest but does not
  add a determinism question we cannot already ask — the knobs, the contention and the tail all
  behave the same with one camera as with two.
- **One 4K stream fits comfortably; two do not.** Measured on the bench: 4K RAW10 @60 is
  **5.3 Gb/s**, so two are 10.6 Gb/s against a 10 Gb/s link. Stereo at 4K therefore needs *both*
  cables, and stereo on one cable forces 1080p. Staying single-camera keeps 4K available with
  headroom and keeps the cabling irrelevant to the measurement.
- **The app is single-channel by construction**: one `find_channel`, one `DataChannel`, one
  `NativeImx274Sensor`. There is no half-built stereo path to be confused by.

`expander_configuration` **is the sensor index**. This bench runs `0`, so every number this lab has
produced came from the *first* camera of the pair.

**We do not do stereo.** If it is ever wanted, the full recipe, the bandwidth table and the
configuration matrix are in `env/hsb_stereo_and_bandwidth.md` — it is a real piece of work (two
channels, the bridge's `0x8` stereo enable, a second capture branch) and a design decision about
what "the measurement" then means, not a config change.

### Related: NVIDIA's own HSB skills

NVIDIA publishes HSB skills (in `NVIDIA/skills`, and shipped inside the hololink repo). They are
good and they are about a **different job** — bringing up and running *NVIDIA's* demo environment.
Know which to reach for:

| Skill | Use it for | In this repo |
|---|---|---|
| `hsb-flash` | Flashing the bridge's FPGA — versions, manifests, per-board commands | **Yes, use theirs.** We have no FPGA-flashing knowledge and should not invent any |
| `hsb-test` | NVIDIA's QA test plans against HSB hardware | Occasionally, for hardware validation. Our equivalent is `determinism-lab-smoke-test`, which tests *our* apps |
| `hsb-setup` | Cloning the HSB repo, building **their** demo container, running **their** examples | **No.** It builds a different environment. We have our own image (`hololink-demo:2.7.0`) and our own apps; following it on a bench machine would give you a second container competing for the same camera |
| `hsb-app` | Discovering and running **their** example applications | **No**, for the same reason — except as a reference for what an example does |
| `hsb-ip-*` | Authoring FPGA IP | Not relevant |

Two facts worth taking from them regardless: **192.168.0.2 is the standard bridge address** (which
is what ours announces, and why the old `192.168.0.3` default in `run_app.sh` was the outlier), and
their platform table maps DMI product names to `IGX Orin` / `AGX Orin` / `AGX Thor` / `DGX Spark`.
Ours is deliberately finer — it distinguishes a T7000 from a T5000, which theirs does not, and that
distinction decides green-context geometry and workload sizing.

### What each front-end needs

They are not interchangeable and each has a prerequisite:

- **RoCE (RDMA)** — needs an RDMA NIC cabled to a sensor bridge, *and* an image built with the
  RDMA userspace. Fastest ingest.
- **UDP sockets** — needs only IP reachability to the bridge. Always available as a fallback,
  and the right first target when bringing up a new bridge.
- **CoE (Camera-over-Ethernet, P1772B)** — needs the Tegra FuSa capture stack in the image, the
  `tegra_capture_coe` driver, *and* a bridge whose FPGA emits CoE. See
  `determinism-lab-troubleshoot` if capture times out.
- **V4L2 (USB webcam)** — needs nothing but a webcam. Use it to get a machine measuring on day
  one, before any sensor bridge is wired.
- **Simulated (`sim`)** — needs *nothing at all*. The app manufactures the frames, at a size and
  over a transport you choose (`memory`, `pcie`, `udp`, `tcp`). Set it in **Hosts → App Configuration → Source**, or `SOURCE=sim` on the command line.

**A machine with nothing plugged into it is still worth onboarding.** That is the normal state of
a devkit on a desk, and `sim` is the answer: the measurement spine, the kernels, the knobs and the
benchmark driver are all identical, so everything except the sensor itself is genuinely under test.
Switch to a real front-end later by changing one field.

Two things to say out loud when you use it, because both are easy to forget once numbers appear:

- It is **not sensor latency**. There is no lens, no exposure and no readout; photon→memory on this
  path is what it costs *this machine* to move N bytes into GPU memory over the chosen transport.
- It is **never selected for you**. A host that quietly measured manufactured frames instead of its
  camera would produce numbers that look entirely real, so `auto` will not pick it.

One thing in its favour that the real front-ends cannot offer: every stamp comes from a single
clock, so photon→memory carries no drift term. On the sensor bridge that span mixes the FPGA's
clock with the host's, which is why it can read 330 ms with the bridge behaving perfectly.

## 4. Build the container image — and know the trap

The image is built by hololink's own script, from the vendored checkout:

```bash
ssh <host> 'cd ~/determinism-lab/external/hololink && bash docker/build.sh --igpu'   # or --dgpu
```

Choose `--igpu` for integrated-GPU platforms and `--dgpu` where the measured GPU is discrete.
The script refuses `--dgpu` on platforms that have no supported discrete configuration, which is
a useful sanity check on your discovery.

**Back up first.** The build overwrites the `hololink-demo` and `hololink-prototype` tags that
every app on the machine runs from. If it fails or regresses you want a one-command way back:

```bash
ssh <host> 'docker tag hololink-demo:2.7.0 hololink-demo:2.7.0-backup && \
            docker tag hololink-prototype:2.7.0 hololink-prototype:2.7.0-backup'
```

### The trap: RoCE support is decided by a cable, at image-build time

`docker/build.sh` probes `/sys/class/infiniband/` **while building the image** and passes the
result as `--build-arg IBV_DEVICES`. If your RDMA NIC is not cabled and up at that moment, the
directory is empty, the RDMA packages are skipped, and hololink cannot build its RoCE receiver —
**and that decision is frozen into the image**. Cabling the NIC afterwards changes nothing until
somebody rebuilds.

There is a second, independent gate: `python/setup.py` sets `-DHOLOLINK_BUILD_ROCE` by probing
`/sys/class/infiniband` *inside the docker build*, where it is never populated. So even with the
libraries installed, the receiver is not built.

If you need a **RoCE-capable image before the NIC is cabled** — which is the normal case when
hardware arrives before cables — apply the two local workarounds in
`references/roce_image_build.md`. Availability is a build-time question; *selection* should stay
a runtime one, so building RoCE in ahead of time is correct, not premature.

## 5. Verify the image, do not trust the build log

```bash
ssh <host> 'docker run --rm hololink-demo:2.7.0 sh -c "
  echo -n \"libibverbs: \"; ldconfig -p | grep -c libibverbs
  T=/usr/local/lib/python3.12/dist-packages/lib/cmake/hololink/HololinkTargets.cmake
  echo -n \"roce_receiver: \"; grep -qc roce_receiver \$T && echo yes || echo no
  echo -n \"coe operators: \"; grep -o \"operators::[a-z_]*coe[a-z_]*\" \$T | sort -u | tr \"\n\" \" \"; echo"'
```

Interpretation:

- `libibverbs: 0` → this image has no RDMA userspace. RoCE cannot be built, regardless of what
  hardware the host has.
- `roce_receiver: no` with `libibverbs: 2` → the libraries are installed but the wheel build
  still declined; you hit the `setup.py` gate.
- `fusa_coe_capture` present → CoE is possible on this image. Only `linux_coe_receiver` is not
  enough — that is a helper class, not the capture operator.

Record what you found. `determinism-lab-setup` uses it, and it explains later "why does this
machine not have X" questions without re-investigating.

## 6. Hand off

Onboarding is complete when you can state, with evidence:

- the machine's GPUs and which one will be measured
- the capture path it will use, and which others it *could* use
- what the image supports (RoCE / CoE / neither)
- whether it has a display, and whether the kernel is RT

Then continue down the chain. This skill builds the **container image**, which is per-machine and
built once; the next one builds the **apps**, which are rebuilt whenever the source changes. That
is the whole distinction between them, and it is worth knowing before wondering which you need.

| next | skill | |
|---|---|---|
| → | `determinism-lab-setup` | sync source, configure cmake, build the apps, verify what linked |
| → | `determinism-lab-build-engines` | TensorRT engines for **this GPU's architecture** |
| → | `determinism-lab-smoke-test` | prove every combination on this machine produces its spans |

The dashboard needs no further action: the device's pane stops saying "New host device. Please
set up using agents." by itself, the moment records arrive.

If anything above misbehaves, `determinism-lab-troubleshoot` maps symptoms to causes. It is
deliberately outside this sequence — it is what you reach for when the sequence broke.

## Adding a genuinely new platform class

If this is a platform nobody has onboarded before (say x86), expect the capture path to be the
only thing that needs thought. A machine with a USB webcam reuses the V4L2 path unchanged; a
machine with an RDMA NIC and a sensor bridge reuses RoCE; **a machine with neither reuses `sim`,
which needs no hardware at all** and gets you a full set of measurements the same afternoon. Write
down what you discovered and move on — the measurement, the kernels, the knobs and the dashboard
are platform-independent by construction, and if you find yourself wanting to special-case them,
that is a signal something belongs in the capture layer instead.

That claim has been tested rather than asserted: adding the synthetic front-end touched one new
source pair, one line in the factory, one enum value and the launcher — and **neither
application's `compose()` changed**. If a new ingest ever needs you to edit an app's graph, the
capture layer is missing something. See `determinism-lab/env/synthetic_source_design.md` for the
file-by-file cost.
