# iGPU + dGPU on IGX Thor — findings (NOTHING APPLIED)

**Goal:** run the desktop and the Holoviz windows on the Thor **iGPU** so the **dGPU stays
compute-only**. Today you must choose between showing the viewers and getting a clean
measurement: with the desktop up we measured compute spikes to **70 ms** under AI load vs
**3.15 ms** headless.

Everything below is investigation. **No configuration was changed.**

## Headline: we are in the NON-DEFAULT configuration

NVIDIA's IGX Thor docs say the platform default is the opposite of what this box is set to:

> "By default, display and graphics output are enabled on the iGPU. While the system uses the
> iGPU for display and graphics by default, the dGPU is available for compute tasks."
> — [IGX Developer Guide, dGPU Support](https://docs.nvidia.com/igx/user-guide/latest/SW/gpu/dgpu-support.html)

Someone deliberately moved display to the dGPU on this machine, following the documented
"desktop on dGPU" recipe. Confirmed on the box:

```
/etc/environment          NV_DISABLE_IGPU_GRAPHICS=1        <- disables iGPU graphics entirely
/etc/X11/xorg.conf.pci    BusID "PCI:9@4:0:0"   (dGPU)
                        # BusID "PCI:1:0:0"    (iGPU — commented out)
```

**That is why `vulkaninfo` only enumerates the dGPU.** It is not a driver gap; iGPU graphics is
switched off by an env var. Reverting is the documented recipe in reverse: drop
`NV_DISABLE_IGPU_GRAPHICS`, swap the `BusID` back to `PCI:1:0:0`, **move the monitor cable to an
iGPU port**, reboot.

## The blocker that actually matters: one CUDA device per process

From the internal CUDA-on-IGX page (Confluence, *IGX - CUDA concurrent usage of iGPU and dGPU*):

> "Concurrent usage from separate process (with restrictions). **CUDA will support only 1 device
> in a process.** … Application has to spawn separate processes if they intend to use both GPUs
> and then use IPC mechanisms for sharing memory between GPUs."

> "**IMPACTED: GFX, at least Vulkan**, has interactions between RTX features and CUDA and thus
> gets limited by CUDA enumerating one device per process."

We verified the one-device rule directly on this machine:

```
CUDA_VISIBLE_DEVICES unset  -> cuda dev 0: NVIDIA Thor          sm_110  integrated=1
CUDA_VISIBLE_DEVICES=0      -> cuda dev 0: NVIDIA RTX PRO 6000  sm_120  integrated=0
```

CUDA really does expose exactly one device, and **unset defaults to the iGPU**. (This bit us for
real: engines built without pinning the device came out sm_110 and the app refused them —
"expecting compute 12.0 got compute 11.0".)

**Consequence for this demo:** Holoviz-on-iGPU + CUDA-on-dGPU **inside one process is not a
supported configuration**. Our current app does exactly that — Holoviz and the CUDA pipeline in a
single process — so the iGPU split cannot work in the single-app build no matter how the display
is configured.

**This makes the distributed (multi-process) app a prerequisite, not just a nice comparison.**
The two workstreams are coupled: separate processes are the supported way to use both GPUs, and
they are also what the V2 architecture already gives us.

## Second blocker: driver release

```
driver 580.00   /   R38 (rel-38), IGX-SW 2.0
```

Internal notes are explicit that this is the release *before* coexistence was supported:

> "on older rel-38 / R580, running the app on a different GPU from X11 was not officially
> supported; **rel-39/R595** is where the explicit single-X-server/offload coexistence guidance
> appears" — NVbug 5954340 *"[r595] dGPU+iGPU use on a single X server"*, and NVbug 5929651
> where the same symptom on rel-38 was closed with *"please recheck this on rel-39"*.

So even with the display moved, we may hit known rel-38 bugs. **An IGX-SW 2.1 / rel-39 upgrade is
probably a precondition** — worth confirming before spending bench time.

## The selection knobs (for when we do try it)

Per the rel-39 guidance, GPU selection is env-var driven, not ICD-file surgery:

```bash
export __NV_PRIME_RENDER_OFFLOAD=1
export __VK_LAYER_NV_optimus=NVIDIA_only
export __GL_DeviceModalityPreference=1   # 1 = Vulkan on iGPU, 0 = Vulkan on dGPU
export CUDA_VISIBLE_DEVICES=0            # CUDA on dGPU
```

Other gotchas worth remembering:
- **Ray-tracing Vulkan extensions require graphics and CUDA on the same GPU within a process** —
  fine for us (Holoviz does not need RT), but it is why the split is fragile in general.
- **No direct iGPU access to dGPU vidmem** — cross-GPU sharing goes through system memory, so a
  viewer on the iGPU means a copy. Off the critical path, so acceptable.
- **X11 only.** IGX-SW 2.0 does not guarantee Wayland/EGLDevice stability.
- Container Toolkit had bugs injecting **conflicting Vulkan ICDs on iGPU systems**; a recent
  toolkit matters once Holoviz runs containerised on the iGPU.

## Recommended order (all needs the user present)

1. **Confirm the release question first.** If rel-38 genuinely cannot do this, everything else is
   wasted bench time — decide whether an IGX-SW 2.1 upgrade is on the table.
2. **Do it in the distributed app, not the single app.** One process cannot hold both GPUs, so
   the viewer must be its own process regardless.
3. Only then touch the display config — and with physical access, since the monitor has to move
   to an iGPU port.

## Why nothing was applied

Changing `xorg.conf` and `/etc/environment` while the user is away risks leaving them without a
desktop: the monitor is physically on the dGPU, and NoMachine rides on the same X server. SSH
would survive, so it is recoverable — but it is not an unattended change, and per the above it
would not even deliver the viewers without the multi-process split and probably a driver upgrade.

## Related internal references

- [IGX Developer Guide — dGPU Support](https://docs.nvidia.com/igx/user-guide/latest/SW/gpu/dgpu-support.html)
- Confluence: *IGX - CUDA concurrent usage of iGPU and dGPU* (the one-device-per-process rule)
- NVbug 5954340 — *[r595] dGPU+iGPU use on a single X server*
- NVbug 5929651 — OGL/EGL/Vulkan apps run on Thor GPU despite CUDA_VISIBLE_DEVICES (rel-38; "recheck on rel-39")
- gdrive: *Technical restrictions/limitations on IGX - THOR platform* (ray-tracing/context rule)
- NVbug 5885398 — *IGX Thor CX-7 RDMA to dGPU crashing* — relevant to our RoCE-into-dGPU path; worth
  reading given we depend on exactly that.

---

## CORRECTION (2026-07-26): the iGPU IS visible to Vulkan *inside the container*

An earlier section of this document said Vulkan enumerates only the dGPU, so Holoviz could not
target the iGPU at all. **That was measured on the host and does not hold inside the container**,
which is where Holoviz actually runs.

| Vulkan device | host | container |
|---|---|---|
| RTX PRO 6000 (dGPU) | yes | yes |
| NVIDIA Tegra NVIDIA Thor (iGPU) | **no** | **yes** |

Cause: the host sets `NV_DISABLE_IGPU_GRAPHICS=1` in `/etc/environment`. Container processes do not
inherit it, so `vulkaninfo` in `hololink-demo:2.7.0` reports both NVIDIA devices (plus llvmpipe).

So the precondition I thought was missing is already satisfied, and no IGX-SW 2.1 upgrade, driver
change, or display reconfiguration is needed to *render* on the iGPU.

### What is still open

1. **HolovizOp has no device-selection parameter** (checked `holoviz.hpp`). Steering it to the iGPU
   would have to go through the Vulkan loader / CUDA ordinal (`CUDA_VISIBLE_DEVICES`,
   `VK_LOADER_DEVICE_SELECT`, PRIME offload vars). Untested.
2. **Presentation still crosses GPUs.** The X server and the physical monitor are on the dGPU, so
   rendering on the iGPU means presenting to a dGPU-driven display. That may fail or may cost a
   copy — has to be measured, not assumed.
3. **This does NOT by itself deliver the determinism win.** The measured spike cause was the
   *desktop* (Xorg + gnome-shell + NoMachine) doing periodic work on the measurement dGPU. Moving
   Holoviz to the iGPU does not move Xorg. The 70ms -> 3ms result came from stopping gdm, which the
   dashboard's "Disable Graphics" button already does.

   Moving Holoviz to the iGPU is therefore about **keeping the viewers usable while the dGPU stays
   clean** — a usability win on top of the determinism win, not a substitute for it. Moving the
   whole desktop to the iGPU remains a separate, riskier host-level change (Xorg is hard-pinned via
   `BusID "PCI:9@4:0:0"` and the monitor is on the dGPU).

### Cheapest next experiment (no host changes, reversible)

Run the app with `--show-camera` inside the container with the CUDA/Vulkan device steered at the
iGPU and see (a) whether Holoviz starts, (b) which device `nvidia-smi` shows the rendering on.
Requires no `/etc/environment` edit and no display reconfiguration.
