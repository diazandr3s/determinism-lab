# GPU Clock Locks — Determinism Lab

**Why:** pin GPU SM (and where possible memory) clocks so latency is deterministic — no DVFS
ramp/jitter between frames. Locking to a *fixed, sustainable* clock (≈90 % of max, or the board's
real sustained ceiling) beats locking to nameplate max, which most of these boards can't hold.

> ⚠️ **All of these are RUNTIME-ONLY — they are lost on every reboot.** Either re-apply manually
> after each boot (`scripts/lock_gpu_clocks.sh` on each host), or install the boot-time systemd
> unit **once per host**: `bash scripts/install_clock_lock_service.sh` (creates + enables
> `determinism-clocks.service`, which runs the lock script at every boot). Apply immediately
> without rebooting via `sudo systemctl start determinism-clocks.service`.

Applied 2026-07-24. Verified under sustained load (looping the Depth Anything TRT engine via `trtexec`).

## Per-device

| Host | GPU | Mechanism | SM lock | Mem lock | Verified under load |
|------|-----|-----------|---------|----------|---------------------|
| **T7000** | RTX PRO 6000 (dGPU, `nvidia-smi` idx **1**) — PRIMARY | `nvidia-smi` | **2325 MHz** | **13365 MHz** | pins **exactly** 2325 / 13365, zero wobble |
| **T7000** | Thor iGPU (`nvidia-smi` idx 0) — secondary | devfreq | **1242 MHz** | — (shared EMC, not pinned) | SM held at lock |
| **Spark** | GB10 (`nvidia-smi` idx 0) | `nvidia-smi` | **2400 MHz** (holds ~2340) | n/a | stable ~2340 |
| **Mini** | Thor iGPU | devfreq | **1242 MHz** | — (EMC locked-out, see note) | SM held at 1242 |

### T7000 — RTX PRO 6000 dGPU (primary measurement GPU)
Max SM 3090 / MEM 14001. Max-Q board caps sustained SM to ~2347, so lock *below* that (2325) → pins exactly.
```bash
sudo nvidia-smi -i 1 -pm 1          # persistence: keeps locks across driver unload
sudo nvidia-smi -i 1 -lgc 2325      # SM (graphics) clock, MHz
sudo nvidia-smi -i 1 -lmc 13365     # memory clock (supported steps: 14001/13365/7001)
# reset: sudo nvidia-smi -i 1 -rgc; sudo nvidia-smi -i 1 -rmc
```

### Spark — GB10
Max SM 3003. No devfreq / jetson_clocks / nvpmodel on the GB10; `nvidia-smi -lgc` works. Board caps
sustained SM to ~2340, so `-lgc 2400` is not the binding limit but pins/stabilizes it there.
```bash
sudo nvidia-smi -i 0 -pm 1
sudo nvidia-smi -i 0 -lgc 2400
```
`-lmc` / separate memory-clock query is not exposed on GB10.

### Mini + T7000 iGPU — Thor integrated GPU (devfreq)
`nvidia-smi` reports `[N/A]` for these; use the devfreq nodes. GPU SM = `gpu-gpc-0` (max 1386 MHz).
Lock by setting `min_freq = max_freq`:
```bash
echo 1242000000 | sudo tee /sys/class/devfreq/gpu-gpc-0/max_freq    # ~90% of 1386 MHz
echo 1242000000 | sudo tee /sys/class/devfreq/gpu-gpc-0/min_freq
# reset: echo 1386000000 > max_freq ; echo <orig-min> > min_freq
```
**Memory (EMC) can't be software-locked** (`/sys/class/devfreq/bwmgr/{min,max}_freq` = `Permission
denied` even for root and via `jetson_clocks` — likely the Mini's **FUSA** config guarding memory
bandwidth). **But it doesn't matter for determinism:** measured `bwmgr/cur_freq` stays pinned at
**4266 MHz (max) even with the system fully idle** (10/10 samples, Mini idle *and* T7000 under load).
The Grace-Thor platform runs system LPDDR at a fixed max, unlike a phone-class Tegra that DVFSes
memory — so EMC is **de-facto deterministic** already. (`bwmgr`/EMC is the shared system LPDDR used
by CPU + iGPU; the dGPU has its own GDDR, locked separately at 13365 via `-lmc`.) `gpu-nvd-0` (NVDEC,
1557 MHz) is unrelated to the compute path and left alone.

## Notes
- **Persistence mode** (`-pm 1`, dGPU/GB10) only keeps the driver resident so the locks survive a
  driver unload; it does **not** disable display/Vulkan/Holoviz. On the dGPU (drives the T7000
  monitor) it's nearly a no-op since X keeps the driver loaded anyway.
- Boards cap sustained SM clocks well below nameplate max (dGPU 3090→~2347, GB10 3003→~2340,
  Thor 1386 configured max). Lock at/below the real ceiling or the lock won't be the binding limit.
- **iGPU/GB10 memory is not lockable** here; the dGPU is the primary measurement GPU and *is* fully
  locked (SM + MEM), so the demo's headline path is deterministic.
