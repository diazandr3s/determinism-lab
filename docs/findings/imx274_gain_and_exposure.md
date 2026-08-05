# IMX274 digital gain: what the register values actually do

Measured on the T7000 against the bench bridge, 2026-08-04. A static scene, 300 frames per point,
first third discarded; brightness is `roi_mean`, which the pipeline already records per frame in
the low 32 bits of the wire record's `aux` field.

| `--digital-gain` | roi_mean | vs the floor |
|---|---|---|
| 0 | 1197.6 | ×1.00 |
| 1 | 1199.3 | ×1.00 |
| 2 | 2322.2 | ×1.94 |
| 3 | 2287.5 | ×1.91 |
| 4 | 4501.8 | ×3.76 |

## Two things this settles

**Odd values do nothing.** 0 and 1 are the same image; 2 and 3 are the same image. The register
pairs up, so brightness is `2^floor(value/2)`: every step of **two** doubles it.

**1 is already the floor.** "Can it go lower than 1?" — no. 1 and 0 are identical, so digital gain
is already at unity. Anything darker has to come from **exposure** or **analog gain**, which are
separate registers and separate flags.

The measured ratios are 1.94 and 3.76 rather than exactly 2 and 4. Close enough to call it a
power of two; the shortfall is presumably a small pedestal in the ROI mean that does not scale.

## Why the default was wrong for a lit scene

Bring-up applies `set_digital_gain_reg(4)` — copied from hololink's `imx274_player`, which every
one of their examples does — so the lab has always run at **4× the sensor's floor**. Add a lamp to
a scene already amplified 4× and it blows out. `DIGITAL_GAIN=1` (or 0) is unity and was visibly
correct on this bench.

The default stays 4 in the code, because changing it silently would move every image this lab has
produced. It is a flag now, which is the part that was missing.

---

# Auto-exposure: investigated, not built

## The sensor cannot do it

The IMX274 is a raw sensor with no on-chip AE. The SDK exposes exactly `set_exposure_reg`,
`set_analog_gain_reg`, `set_digital_gain_reg` — three registers to write, no metering, no
convergence. Any AE has to be a host-side control loop.

## Most of the machinery already exists

- **The measurement**: `roi_mean` is computed on the GPU every frame and already lands in `aux`.
  Nothing new is needed to know how bright the image is.
- **The actuator**: `start_latency_probe()` already runs a thread that writes the gain register
  periodically over I2C, on a live pipeline, without disturbing the graph. That is the same shape
  an AE loop needs.

So a first version is roughly: read `roi_mean`, compare against a target, step exposure, repeat at
a few Hz. On the order of 100–150 lines, plus a flag and some tuning of the step rule. **A day,
not a week.**

## Three reasons it should not be the default

1. **`roi_mean` does not always exist.** It comes from `RoiReduceOp`, the *roi* critical kernel.
   With `--critical-kernel nbody` or `off` there is no ROI mean in `aux`, so an AE loop built on it
   would silently stop metering on exactly the configurations the lab runs most for heavy work.
   AE would need its own statistic, which means its own kernel on the critical path — a new
   operator between capture and measurement, in the span being measured.
2. **It is another perturbation source.** Periodic I2C writes over the bridge are precisely the
   class of thing that has occupied the last two days: small, periodic, and landing in the tail.
   It would have to stand down during a benchmark capture, like the log reader and the host probe
   already do.
3. **It makes runs irreproducible in a lab whose subject is reproducibility.** Two runs of the
   "same" registered experiment would use different sensor settings depending on the light in the
   room. Latency would not change, but "same configuration" would stop being true, and the
   experiment config that gets captured and replayed would no longer describe the run.

## The better shape, if it is wanted

**One-shot, then freeze.** A `--auto-exposure` that converges over a second or two, writes the
values it settled on, prints them, and stops. The image is right, the run is reproducible, and the
chosen exposure can be recorded in the run sidecar and captured by a registered experiment like
any other setting.

Same effort as the continuous version minus the loop, and it fits what this lab is for: you want a
correctly exposed image *and* a number you can defend. A demo that silently re-exposes itself
between two runs of an A/B is a demo that cannot explain its own results.

Still needs a metering statistic that survives `--critical-kernel off`, which is the one piece of
real design work rather than plumbing.
