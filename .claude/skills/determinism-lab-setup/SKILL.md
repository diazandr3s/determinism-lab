---
name: determinism-lab-setup
description: Build the Determinism Lab measurement apps ON A DEVKIT OR MEASURED DEVICE - sync the source to it, configure cmake with the capabilities that machine actually has, build critical_path and critical_path_distributed, and verify the right capture receivers got linked in. Use AFTER the device has been onboarded, when someone says the app "won't build" or "won't start" on a device, when a source change needs deploying to devkits, when a rebuild is needed after a container image change, or when a host is running a stale binary (charts empty, wire-version rejected, a fix that "didn't take"). Also use when asked how the apps are deployed to devices. NOT for setting the repo up on your own laptop and NOT for a first-time install - that is determinism-lab-start-here, which must be done before this.
---

# Building the Determinism Lab apps on a device

Two applications, built from one source tree:

- **`critical_path`** — the single-process build. Capture → prepare → critical kernel →
  instrumentation, with the AI antagonist and viewers as branches of the same graph.
- **`critical_path_distributed`** — the distributed build. The same pipeline split across processes joined
  by UCXX (roles: `critical`, `ai`, `camviz`, `depthviz`), so the antagonist contends from
  another process and container.

Both are built by the same cmake project and share the measurement spine, which is what makes
their numbers comparable.

Run `determinism-lab-onboard` first. This skill assumes you know the machine's GPUs, capture
path and what its container image supports.

## Work from the laptop, over SSH — not on the device

The builds RUN on the device; they have to, since binaries and engines are architecture-specific.
But drive them from your workstation and keep the source there. Three reasons, in order of how
badly they bite:

1. **The laptop's tree is the source of truth and the sync is one-way.** Deployment is
   `rsync --checksum src/ <host>:~/determinism-lab/src/`. Edit on the device and the next sync
   silently reverts it — no conflict, no warning, just a confusing hour wondering why a fix
   "didn't take".
2. **A compile on a measurement host inflates that host's own latency.** Cores are not isolated
   here, so building while it measures means measuring your own build.
3. The dashboard, the registry and these skills all live on the laptop. Splitting a session
   across two machines is how an edit ends up in the one place nothing reads.

Agent session on the laptop; `ssh` / `rsync` / `docker run` out to the device.

## 1. Sync the source

The device builds from its own copy of the tree, so it must actually be up to date.

```bash
cd determinism-lab
rsync -rl --no-times --checksum --exclude '.DS_Store' src/ <host>:~/determinism-lab/src/
rsync -rl --no-times --checksum scripts/run_app.sh <host>:~/determinism-lab/scripts/
```

`--no-times --checksum` is not decoration. Plain `rsync -a` preserves modification times, so a
file whose content changed can land with an *older* mtime than the object built from it — `make`
then decides there is nothing to do and you spend the next hour debugging a fix that was never
compiled. Sync by content, always.

`-rl` rather than `-a` for the same reason: `-a` implies `--times`.

## 2. Configure

```bash
ssh <host> 'docker run --rm -v $HOME/determinism-lab:/work -w /work/build \
  hololink-demo:2.7.0 cmake /work/src'
```

Read the configure output. It tells you what this machine can build:

```
-- no hololink::operators::roce_receiver in this image (no RDMA userspace at hololink
   build time) -- building without the RoCE front-end
-- hololink::operators::fusa_coe_capture found -- CoE front-end available
```

Three capability flags come out of this:

| Flag | Meaning | If it is off |
|---|---|---|
| `HAVE_HOLOLINK` | Sensor-bridge stack available | Only the V4L2 webcam path builds |
| `HAVE_ROCE` | RDMA receiver available | Falls back to UDP sockets |
| `HAVE_COE` | Tegra FuSa CoE capture available | CoE front-end not built |

A machine with **no** sensor bridge should still configure with `-DHAVE_HOLOLINK=ON` if its
image supports it. Building a capability you are not using today costs nothing and means
cabling a bridge later is a config change rather than a rebuild. Only turn it off if the image
genuinely lacks hololink.

**Do not trust `CMakeCache.txt` for `HAVE_ROCE`/`HAVE_COE`.** The cache holds the *option
default*; the CMakeLists overrides these internally when a target is missing, without writing
back. The configure message is authoritative — or check the binary (step 4).

## 3. Build

```bash
ssh <host> 'docker run --rm -v $HOME/determinism-lab:/work -w /work/build \
  hololink-demo:2.7.0 cmake --build . -j 6'
```

**Never build on a machine while it is measuring.** A compile saturates the cores and inflates
that host's critical-path latency — you will be measuring your own build. Stop the app first:

```bash
ssh <host> 'bash ~/determinism-lab/scripts/run_app.sh stop'
```

Build failures that mean something specific, rather than "it broke":

- `'hololink' was not declared in this scope` — a hololink-only operator is referenced outside a
  `#ifdef HAVE_HOLOLINK` guard. It compiles on machines that have the stack and fails on those
  that do not, so it will only ever show up on the leanest host.
- `No rule to make target 'X'` — the build directory predates a new subdirectory. Re-run cmake.
- `'cuda.h' file not found` in an editor but not on the device — that is the local language
  server lacking CUDA headers. Only the device build matters.
- `undefined reference to vtable for holoscan::ops::<Op>` — the operator is *used* on a code path
  the compiler always sees, but *linked* only inside an `if(HAVE_…)` block in CMakeLists. Move
  the link line out of the guard. Availability and selection are different questions: an op with
  no hololink dependency belongs in the unconditional link list even if only one front-end
  calls it.

### The configuration no bench machine builds

Every machine here builds with the full capability set. So a capability-guard mistake compiles on
every host you would normally try, and fails only on the leanest one — which is, by definition,
the machine you do not have in front of you.

```bash
scripts/build_matrix.sh <host>       # full, no-roce, no-hololink
```

It builds three *real* deployments (not arbitrary flag combinations) in scratch directories and
removes them on success, leaving `./build` untouched. Roughly three minutes.

Run it after changing a `#ifdef HAVE_…` guard, a `target_link_libraries` block, or the set of
operators an app constructs. It earns its keep immediately: merging the webcam app into the
sensor-bridge one left the single graph naming `BayerDemosaicOp` in a branch a webcam host
compiles but never takes, while that op was linked only under `HAVE_HOLOLINK`. All three bench
hosts built and ran perfectly; `-DHAVE_HOLOLINK=OFF` failed at link.

Its cleanup runs *inside* the container, and yours should too. The build runs as root there, so a
plain `ssh … rm -rf` on a build tree emits several hundred `Permission denied` lines and deletes
nothing.

## 4. Verify what actually got linked

Configure messages describe intent; the binary is the truth. This catches the case where a link
line changed but the compile definition did not, which is silent and produces a working binary
with the wrong front-end.

```bash
ssh <host> 'B=~/determinism-lab/build/apps/critical_path/critical_path
  printf "roce=%s coe=%s sockets=%s v4l2=%s\n" \
    "$(nm -C $B | grep -c RoceReceiverOp)" \
    "$(nm -C $B | grep -c FusaCoeCapture)" \
    "$(nm -C $B | grep -c LinuxReceiverOp)" \
    "$(nm -C $B | grep -c V4L2VideoCaptureOp)"'
```

A zero where you expected a non-zero means that receiver is not in the binary, whatever cmake
said. Note the single-process app currently selects its HSB receiver at *compile* time, so
exactly one of `roce`/`sockets` will be non-zero — that is expected, not a fault.

## 5. Lock the GPU clocks — do this before measuring anything

A GPU left on its normal governor changes clock under load and thermal pressure. Every latency
number you take on it then carries that variation, and worse, an A/B comparison can be measuring
a clock difference rather than the change you made. Locking the SM (and memory, where the board
allows it) to a fixed, *sustainable* clock removes that variable entirely.

Sustainable is the operative word: locking to nameplate maximum is worse than not locking,
because most boards cannot hold it and drop back under sustained load, reintroducing exactly the
variation you were trying to remove. Lock a little below the board's real ceiling instead.

```bash
ssh <host> 'bash ~/determinism-lab/scripts/lock_gpu_clocks.sh'
```

The script detects what the machine has and applies per-device values (recorded and justified in
`docs/findings/gpu_clock_locks.md`). It is idempotent. Two mechanisms, because they are genuinely different
devices:

- **discrete / SBSA GPUs** — `nvidia-smi -pm 1`, `-lgc`, `-lmc`
- **integrated Tegra GPUs** — devfreq, by writing `min_freq` and `max_freq` under
  `/sys/class/devfreq/gpu-gpc-0`. `nvidia-smi -lgc` does not work here, and the memory
  controller is shared, so on some boards it cannot be pinned at all

**The locks are runtime-only and are lost on every reboot.** That is the part that actually
bites: a machine quietly reverts to its governor after a power cycle, and nothing tells you.
Install the boot-time unit once per host:

```bash
ssh <host> 'bash ~/determinism-lab/scripts/install_clock_lock_service.sh'
ssh <host> 'sudo systemctl start determinism-clocks.service'   # apply now, do not wait for a reboot
```

Verify — and check the *clocks*, not just that the service is green:

```bash
ssh <host> 'systemctl is-enabled determinism-clocks.service
  nvidia-smi --query-gpu=index,name,clocks.sm,clocks.mem,persistence_mode --format=csv,noheader
  G=/sys/class/devfreq/gpu-gpc-0; [ -e $G/min_freq ] && echo "devfreq $(cat $G/min_freq) $(cat $G/max_freq)"'
```

`min_freq == max_freq` on the integrated path, and the discrete GPU sitting exactly on its target
rather than near it, are what tell you the lock took. A service that is `enabled` proves only that
it will run at boot.

## 5a. Bring up the sensor-bridge NIC — sensor-bridge hosts only

Before PTP, the link itself: static address, host route to the bridge, MTU 4096, 4096 rx ring.
Nothing here is detectable, because the link has no address yet — that is what the script sets up —
so the interface is an argument.

```bash
ssh <host> 'ip -br link'                        # find the port cabled to the bridge
ssh <host> 'IFACE=<nic> bash -s' < scripts/nic_setup.sh
```

Defaults are the hololink ones (`192.168.0.101/24` toward a bridge at `192.168.0.2`); override
with `HOST_IP=` and `CAM_IP=` for a bridge on a different subnet. Run with no `IFACE` and it lists
the candidate interfaces rather than guessing.

Skip this entirely on USB and synthetic hosts — they have no bridge link.

## 5b. Install PTP as a real service — on sensor-bridge hosts

The bridge stamps every frame from a clock a host supplies over PTP. If nothing disciplines that
clock, `photon→memory` becomes a slowly-growing fiction while every other number looks perfect.

```bash
ssh <host> 'bash ~/determinism-lab/scripts/install_ptp_service.sh'
```

It finds the bridge-facing interface by asking the kernel for the route to `192.168.0.2`, so it
needs no per-machine table. If your bridge is elsewhere, or the routing table is unusual:
`HSB_IP=<addr>` or `IFACE=<nic>`. It writes `/etc/linuxptp/hsb-ptp.conf` itself — the copy at
`scripts/hsb-ptp.conf` is a reference, not an input.

This installs `hsb-ptp4l` and `hsb-phc2sys` as **real** systemd units with `Restart=always` and
boot persistence. They were previously started with `systemd-run --collect`, which creates
transient units with no restart policy — pulling the HSB cable re-created the PTP device, `phc2sys`
died on a stale handle, never returned, and cost a full day of wrong measurements.

Verify the servo is actually locked, not merely running:

```bash
ssh <host> 'sudo journalctl -u hsb-phc2sys -n 3 --no-pager -o cat'   # want "s2" and a small offset
```

**With two bridge hosts, run only one at a time.** They end up in one PTP domain and BMCA elects a
single grandmaster for both, so the other host silently measures against a clock it does not
control. See `docs/findings/ptp_two_hosts_one_bridge.md`.

## What a ready machine actually has

Everything below is produced by this skill or the two either side of it. If a host misbehaves,
check the list before debugging anything subtler — a missing item here looks like a mystery.

| Artifact | Made by | Needed for |
|---|---|---|
| Registry entry | dashboard Settings → Add New Host Device (`determinism-lab-start-here`) | anything at all; nothing else knows the machine exists |
| Container image `hololink-demo:2.7.0` | `determinism-lab-onboard` | every run |
| `~/determinism-lab/src` + `build/` | this skill, steps 1–3 | every run |
| TensorRT engines under `models/` | `determinism-lab-build-engines` | only the AI workload; the bare pipeline runs without them |
| Locked GPU clocks (`clock-lock` service) | step 5 | comparable numbers; without it results carry an UNLOCKED flag |
| NIC on the bridge link | step 5a | sensor-bridge hosts only |
| `hsb-ptp4l` + `hsb-phc2sys` services | step 5b | sensor-bridge hosts only — and photon→memory is fiction without them |
| `results/` on the device | created by the app | the dashboard tails these files |

USB and synthetic hosts need neither 5a nor 5b. A **synthetic** host needs nothing cabled at all,
which is what makes it the way to prove a bare devkit works end to end.

## 6. Confirm it runs

Start the bare critical path, no AI, no viewers — the smallest thing that proves capture works:

```bash
ssh <host> 'SOURCE=v4l2 HOST_ID=<n> KERNEL=roi \
  bash ~/determinism-lab/scripts/run_app.sh start'
sleep 30
ssh <host> 'systemctl is-active critical-path'
```

Use `SOURCE=v4l2` for a webcam host, or `SOURCE=roce` plus the bridge IP and expander setting
for a sensor-bridge host. Then check that records are being written:

```bash
ssh <host> 'ls -t ~/determinism-lab/results/run_*.bin | head -1 | xargs stat -c%s'
```

A growing file means capture, preparation, the kernel and instrumentation all work. Records are
64 bytes each (wire v3), so ~3.8 KB/s at 60 fps.

Then run `determinism-lab-smoke-test` for real coverage — a single start proves one path, not
the platform.

## 7. Deploying a source change to several machines

```bash
for h in <host1> <host2> <host3>; do
  ssh $h 'bash ~/determinism-lab/scripts/run_app.sh stop' >/dev/null 2>&1
  rsync -rl --no-times --checksum --exclude '.DS_Store' src/ $h:~/determinism-lab/src/
  ssh $h 'docker run --rm -v $HOME/determinism-lab:/work -w /work/build \
    hololink-demo:2.7.0 cmake --build . -j 6' 2>&1 | grep -E 'error:|Built target'
done
```

Build **every** machine after a shared-code change, not just the one you were testing on. Most
regressions in this project have been code that was correct on the developer's host and wrong on
a platform with a different capability set — the failure surfaces only where the `#ifdef` goes
the other way. Then run the smoke test across all of them.

## Which apps and where

```
~/determinism-lab/
├── src/                     source tree (rsync target)
├── build/                   cmake build directory
│   ├── apps/critical_path/critical_path
│   └── apps/critical_path_distributed/critical_path_distributed
├── models/                  TensorRT engines (see determinism-lab-build-engines)
├── results/                 run_<ts>_host<N>.bin + .json, ai_host<N>.bin
└── scripts/run_app.sh       launcher (start | stop), driven by the dashboard
```

`results/` grows unbounded — a long-lived host accumulates hundreds of megabytes. Nothing prunes
it, so clear old runs when disk matters. Only the newest run is ever read live.
