# Act 1 — The Determinism Lab

HSB determinism-under-load demonstration across IGX Thor Mini, IGX Thor T7000, and DGX Spark.
Full spec: [ACT1_DETERMINISM_LAB.md](ACT1_DETERMINISM_LAB.md).

**Status: Stage 0 (environment provisioning) in progress.**

## Pinned versions

| Component | Version |
|---|---|
| hololink (HSB) | 2.7.0 (`external/hololink` submodule) |
| Holoscan SDK | ≥ 4.4.0 |
| CUDA | ≥ 13.1 |
| NVIDIA driver | ≥ R560 (CUDA Green Context requirement) |
| IGX OS (Thor boxes) | 2.0, PREEMPT_RT kernel |
| DGX OS (Spark) | stock, non-RT (by design) |

## Layout

- `env/` — provisioning: host inventory, NIC/PTP setup, container builds, version gates
- `src/` — Holoscan apps + operators (`critical` branch = latency-critical path, `gpu_load` branch = Depth Anything GPU pressure)
- `hostagent/` — per-host supervisor (launch / fast-restart with knob flags)
- `dashboard/` — Mac-side metrics aggregator (FastAPI) + web UI (uPlot)
- `scripts/` — `labctl.py` orchestration, demo sequence, stage gates
- `results/` — captured per-configuration statistics

## Bring-up (Stage 0)

```sh
# one-time per bench: SSH aliases t7000/mini/spark in ~/.ssh/config, key auth, NOPASSWD sudo
./env/inventory.sh            # collect per-host facts -> env/inventory/*.txt
# then: env/nic_setup.sh, env/ptp/ptp_up.sh, env/containers/build.sh (per host)
```
