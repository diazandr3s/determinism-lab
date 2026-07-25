# iGPU graphics separation — investigation (NOT applied)

**Goal:** run the desktop and the Holoviz windows on the Thor **iGPU** so the **dGPU stays
compute-only**. That would let the demo show the camera/depth views *and* keep a clean
measurement — today you must choose between them, because graphics on the measurement GPU is the
dominant source of latency spikes (70 ms max with the desktop up vs 3.15 ms headless, under
identical AI load).

**Status: investigated read-only, nothing changed.** Three findings below make this a
bench-visit task rather than a config edit, so it is deliberately left unapplied.

## What is actually on the T7000 today

```
GPUs
  index 0  NVIDIA Thor (iGPU)                       PCI 00000000:01:00.0
  index 1  NVIDIA RTX PRO 6000 Blackwell Max-Q      PCI 00000004:09:00.0   <- measurement GPU

DRM devices
  card0 -> 8181200000.host1x.drm    (Tegra host1x)
  card1 -> 0000:01:00.0             (Thor iGPU)
  card2 -> 0004:09:00.0             (dGPU)
  card3 -> 8808c00000.display       (Tegra display controller)

Display outputs
  card2-DP-4  connected        <- the physical monitor is on the dGPU
  card2-DP-1/2/3, card3-DP-5   disconnected
```

## The three blockers

### 1. Xorg is explicitly pinned to the dGPU
`/etc/X11/xorg.conf` is not auto-detect — it hard-codes the bus:

```
Section "Device"
    Driver  "nvidia"
    BusID   "PCI:9@4:0:0"      # = 00000004:09:00.0, the dGPU
```

Repointing this at the iGPU is a one-line change plus `systemctl restart gdm`, and it is
reversible — but see (3).

### 2. The physical monitor is wired to the dGPU
Only `card2-DP-4` reports `connected`, and card2 is the dGPU. Even with Xorg moved to the iGPU,
**the attached monitor would go dark** unless either:
- the cable is physically moved to an iGPU output (**requires someone at the bench**), or
- we accept a virtual display only (NoMachine supplies one, so remote desktop would still work).

### 3. Vulkan does not enumerate the Thor iGPU  ← the real blocker
Holoviz renders through Vulkan, and on this machine Vulkan currently sees exactly one device:

```
vulkaninfo --summary
    deviceName = NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition
```

No Thor iGPU. Until the iGPU appears as a Vulkan device, **Holoviz cannot be pointed at it at
all** — so the half of this that matters most for the demo (moving the *viewers* off the
measurement GPU) does not work yet, regardless of what Xorg does.

Worth checking before concluding it is impossible: the ICD search path inside the *container*
(where Holoviz actually runs) may differ from the host, and Tegra ICDs may need to be mounted in.
`/usr/share/vulkan/icd.d/` on the host listed nothing, which is itself suspicious.

## Why this was not applied

Changing `xorg.conf` while the user is away risks leaving them without a working desktop: the
monitor is on the dGPU, so a mis-step blanks the physical screen, and NoMachine sits on top of
the same X server. SSH would survive, so it is recoverable — but it is not a change to make
unattended, and blocker (3) means it would not even buy us the viewers.

## Suggested order when we pick this up

1. Check Vulkan ICDs **inside the container** and see whether the Thor iGPU can be made to
   enumerate. If it cannot, stop — the rest is pointless.
2. If it can: try Holoviz on the iGPU with the desktop left where it is, selecting the device via
   Vulkan device-selection env. That alone moves the *rendering* off the dGPU, which is most of
   the benefit, with no display reconfiguration at all.
3. Only if step 2 is insufficient, consider moving Xorg — and do it with the monitor reachable.

Step 2 is the interesting one: it may deliver the whole win without touching the display config.
