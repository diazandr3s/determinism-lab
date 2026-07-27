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
| RT kernel (`PREEMPT_RT` in `uname -v`) | Whether knob K1 does anything or degrades to plain pinning |

Record the answers. They become the machine's entry in the smoke test and the dashboard.

## 3. Understand the capture path you are onboarding

Pick the front-end this machine will use. They are not interchangeable and each has a
prerequisite:

- **RoCE (RDMA)** — needs an RDMA NIC cabled to a sensor bridge, *and* an image built with the
  RDMA userspace. Fastest ingest.
- **UDP sockets** — needs only IP reachability to the bridge. Always available as a fallback,
  and the right first target when bringing up a new bridge.
- **CoE (Camera-over-Ethernet, P1772B)** — needs the Tegra FuSa capture stack in the image, the
  `tegra_capture_coe` driver, *and* a bridge whose FPGA emits CoE. See
  `determinism-lab-troubleshoot` if capture times out.
- **V4L2 (USB webcam)** — needs nothing but a webcam. Use it to get a machine measuring on day
  one, before any sensor bridge is wired.

A machine with no sensor bridge yet is still perfectly useful: onboard it on V4L2 and switch
later. The measurement spine is identical.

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

Then continue with `determinism-lab-setup` to build the apps.

## Adding a genuinely new platform class

If this is a platform nobody has onboarded before (say x86), expect the capture path to be the
only thing that needs thought. A machine with a USB webcam reuses the V4L2 path unchanged; a
machine with an RDMA NIC and a sensor bridge reuses RoCE. Write down what you discovered and
move on — the measurement, the kernels, the knobs and the dashboard are platform-independent by
construction, and if you find yourself wanting to special-case them, that is a signal something
belongs in the capture layer instead.
