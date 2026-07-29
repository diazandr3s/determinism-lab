"""One description per machine, in one place.

WHY THIS EXISTS
---------------
Adding a host used to mean editing seven host-keyed dicts in aggregator.py (`HOSTS`,
`HOST_SOURCE`, `HOST_ENGINE`, `HSB`, `GREENCTX_SMS`, `NBODY_CRITICAL_SMS`, `NVSMI_INDEX`) and
three more in index.html (`GREENCTX_GEOM`, `GREENCTX_DEFAULT`, `NBODY_CRITICAL_SMS`). Ten places,
in two languages, describing one machine.

That is not merely tedious. Two of those tables had to AGREE across the Python/JavaScript
boundary, and nothing checked that they did:

  * the Mini was missing from `GREENCTX_SMS`, so the app fell back to its compiled default of
    [16, 172] -- a split that does not fit a 20-SM Thor iGPU. It logged "requested SM split
    exceeds device SM count; skipping green context" and carried on. K3 showed as enabled in the
    UI and did nothing whatsoever. A knob that degrades quietly is worse than one greyed out.

  * `GREENCTX_DEFAULT` in the browser and `GREENCTX_SMS` here were, in the JavaScript's own words,
    "two copies of one fact, and the pair is a drift risk worth collapsing once the server
    publishes geometry to the UI". This module is that collapse.

Now: one entry here, and the browser is TOLD. index.html holds no per-host table at all.

WHAT BELONGS HERE, AND WHAT DOES NOT
------------------------------------
Only facts that cannot be discovered at runtime, or that were MEASURED and must not be guessed:

  discoverable  -> the machine reports it, nobody types it. Which receivers exist, which GPU is
                   present, whether the kernel is PREEMPT_RT, which transport `auto` picks. The
                   app already probes all of these; putting them here would let a stale table
                   contradict the hardware.

  measured      -> `nbody_critical_sms` is a sweep result (env/nbody_knee_sweep.md), not a
                   property of the silicon. It has to be written down, and it must NOT be
                   extrapolated: "47 of 188" generalises either as an absolute count or as a
                   quarter of the device, and on a 48-SM GB10 those disagree by 3x.

  cabling       -> `hsb_ip` / `expander` describe how the bench is wired. Discovered the hard way:
                   with the wrong expander configuration the link comes up, PTP converges, the
                   receiver starts, and then no frames arrive, silently.

ADDING A MACHINE is one entry below, plus one in smoke_test.py's HOSTS (which is deliberately
separate -- the test matrix should be able to describe a host the dashboard does not carry).
"""

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class GreenContext:
    """K3's realizable SM geometry for this GPU.

    `step` and `min` describe what the DRIVER will actually hand out, which is not always a
    uniform grid and is not always what `cuDevSmResourceSplitByCount` claims -- a split the driver
    calls realizable can still die at graph activation. These values are what has been LAUNCHED,
    established empirically by running the app at every candidate split (scripts/probe_greenctx.py
    reports the driver's view; this is the subset that ran).
    """
    total: int              # SMs on the device
    step: int               # granularity the driver realizes
    min: int                # smallest partition that works
    default_critical: int   # where the slider starts, absent a kernel-specific floor
    note: str = ""


@dataclass
class PlatformProfile:
    alias: str                       # ssh alias; the IP lives in ~/.ssh/config, not here
    device_family: str               # e.g. "IGX Thor T7000" -- shown in the UI
    results_dir: str = "~/determinism-lab/results"
    source: str = "roce"             # front-end: roce (sensor bridge) | v4l2 (USB webcam)

    greenctx: Optional[GreenContext] = None
    nbody_critical_sms: Optional[int] = None   # measured floor; None = no measurement for this host

    engines: dict = field(default_factory=dict)   # model name -> engine path on the device
    hsb_ip: Optional[str] = None
    expander: Optional[int] = None

    # nvidia-smi index of the GPU the app runs on. NOT the CUDA ordinal: on the T7000
    # CUDA_VISIBLE_DEVICES=0 selects the dGPU, which nvidia-smi enumerates as 1.
    nvsmi_index: int = 0

    # ---- workload sizing, shared with the smoke test ------------------------------------------
    # NOT cosmetic. The N-body default of 32768 is a dGPU number; on a Thor iGPU it blows the
    # frame budget so hard that every span inflates from queueing (prep 1.1 ms -> 34.6 ms), and a
    # test using it would "fail" a perfectly healthy machine.
    bodies: int = 32768
    ai_size: int = 714

    # FALLBACK only -- display presence is PROBED at run time, because it is not a fixed property
    # of the machine: the lab has a control that stops the desktop to free the measurement GPU.
    # A static flag reports a failure when an operator has deliberately turned graphics off.
    has_display: bool = True

    def ui_dict(self) -> dict:
        """The subset the browser needs, so index.html carries no per-host table of its own."""
        d = {
            "device_family": self.device_family,
            "source": self.source,
            "nbody_critical_sms": self.nbody_critical_sms,
            "models": sorted(self.engines.keys()),
        }
        d["greenctx"] = asdict(self.greenctx) if self.greenctx else None
        return d


PROFILES = {
    1: PlatformProfile(
        alias="t7000",
        device_family="IGX Thor T7000",
        source="roce",
        greenctx=GreenContext(
            total=188, step=4, min=4, default_critical=16,
            note="RTX PRO 6000 dGPU. 16/47/94/141 all validated in use.",
        ),
        # env/nbody_knee_sweep.md (188 SMs, 2000 samples/point): N-Body needs ~47 SMs and gains
        # nothing measurable above it, while 16 costs 2x even at 16k bodies and ~6x from 64k up.
        # ROI is flat across the whole range, so it keeps the 16 default -- genuinely free, and it
        # leaves the most for the antagonist.
        nbody_critical_sms=47,
        engines={
            "DA3-SMALL": "/work/models/da3_DA3-SMALL_dgpu.engine",
            "DA3-BASE": "/work/models/da3_DA3-BASE_dgpu.engine",
        },
        hsb_ip="192.168.0.3",
        expander=1,
        nvsmi_index=1,
        bodies=32768,
        ai_size=714,
    ),
    2: PlatformProfile(
        alias="mini",
        device_family="IGX Thor Mini",
        source="roce",           # no RDMA NIC, so `auto` resolves this to LinuxReceiverOp
        greenctx=GreenContext(
            total=20, step=2, min=2, default_critical=4,
            note="Thor iGPU. All nine even splits 2..18 launched and ran at 60 fps.",
        ),
        engines={
            "DA3-SMALL": "/work/models/da3_DA3-SMALL_igpu.engine",
            "DA3-BASE": "/work/models/da3_DA3-BASE_igpu.engine",
        },
        hsb_ip="192.168.0.2",
        expander=0,
        nvsmi_index=0,
        # An eighth of the T7000's body count and well under half its AI resolution: the Thor iGPU
        # is a fundamentally smaller device, and using the dGPU numbers here does not stress it,
        # it queues it.
        bodies=8192,
        ai_size=294,
    ),
    3: PlatformProfile(
        alias="spark",
        device_family="DGX Spark",
        source="v4l2",           # no sensor bridge cabled yet; USB webcam front-end
        greenctx=GreenContext(
            total=48, step=16, min=16, default_critical=16,
            note=("GB10's realizable set is NOT a uniform grid: 4, 12, 16 and 24 work but 8 FAILS "
                  "(the derived min_sm_count of 8 needs six groups and the driver offers four). "
                  "`step` cannot express that, so it stays at the coarse value whose points are "
                  "all known good rather than offering 8 and crashing."),
        ),
        engines={
            "DA3-SMALL": "/work/models/da3_DA3-SMALL_gb10.engine",
            "DA3-BASE": "/work/models/da3_DA3-BASE_gb10.engine",
        },
        nvsmi_index=0,
        bodies=16384,
        ai_size=294,
        has_display=False,   # headless in the rack; probed at run time regardless
    ),
}


def greenctx_split(host_id: int, critical: Optional[int] = None):
    """(critical, load) SM split for this host, or None where K3 is unavailable.

    The pair must sum to the device's real SM count: the UI derives "Rest" from the total, and the
    app rejects a split larger than the device -- which is how the Mini's missing entry turned K3
    into a silent no-op.
    """
    p = PROFILES.get(host_id)
    if not p or not p.greenctx:
        return None
    g = p.greenctx
    crit = critical if critical is not None else g.default_critical
    crit = max(g.min, min(crit, g.total - g.min))
    return (crit, g.total - crit)
