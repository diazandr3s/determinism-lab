"""Who is in the lab, and what kind of machine each one is.

TWO KINDS OF FACT, DELIBERATELY SEPARATED
-----------------------------------------
This module used to be one table keyed by host_id, mixing things that change for completely
different reasons. Splitting them is what makes onboarding a machine from the UI possible without
a code change, and what stops a second T7000 duplicating everything we know about T7000s.

  IDENTITY / CABLING   ->  registry.json, WRITABLE AT RUNTIME, gitignored
      Which machines exist, what to call them, how to reach them, what is plugged into them.
      Changes when someone racks a box. Carries no reasoning, so nothing is lost by it living
      outside review. Holds addresses, which is exactly why it must never be committed.

  PLATFORM CHARACTER   ->  FAMILIES below, IN GIT, REVIEWED
      What an "IGX Thor Mini" is: how its GPU partitions, how big a workload it can carry, which
      engine architecture it needs. Every value here has a reason attached, several of them
      measured over hours. Keyed by FAMILY, not by host -- two Sparks are the same platform, and
      the second one should cost nothing to add.

WHY THAT LINE AND NOT ANOTHER
-----------------------------
The test is "does this value need a WHY?". `greenctx.step` needs three sentences about what the
driver will actually realize; `nbody_critical_sms` needs a sweep. Those cannot live in a JSON file
a UI rewrites -- the reasoning would be stripped on the first save, and the next person would
change 47 to 16 because it looked tidier. An IP address needs no why.

ADDING A MACHINE
----------------
  known family     -> a registry entry. The UI can write it; no code change, no review.
  unknown family   -> a FAMILIES entry, in git, with the geometry MEASURED rather than guessed.
                      Onboarding still works meanwhile: an unknown family gets K3 disabled and
                      conservative sizing, which is honest about what we do not know.

DO NOT EXTRAPOLATE a family's numbers to a new GPU. "47 of 188 SMs" generalises either as an
absolute count or as a quarter of the device, and on a 48-SM GB10 those disagree by 3x. A guess
wearing a measured value's clothes is worse than an absent one, because nobody re-checks it.
"""

import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Optional

# Dashboard modules are intentionally executable directly from ``dashboard/server``. Do not
# rely on another module's import side effect to make the repository package visible: tests,
# support scripts, and field agents import this module independently.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from labctl import catalog as descriptor_catalog  # noqa: E402
from labctl.registry import RegistryFileLock
from labctl.source_validation import (
    PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
    PHYSICAL_SOURCE_POLICY,
    PHYSICAL_SOURCE_POLICY_VERSION,
    RESULT_QUALIFICATION_POLICY_VERSION,
    apply_validation_reference,
    canonical_sha256,
    current_validated_sources,
    derive_qualification_scope,
    invalidate_physical_validation,
    invalidate_physical_source_validation,
    readiness_environment_sha256,
    synthetic_smoke_ready,
    validation_reference,
)
from labctl.util import atomic_write_json

# Runtime registry. Beside the server that owns it, and GITIGNORED because it holds addresses.
# Overridable for tests.
#
# It used to sit under env/, back when that directory was three things at once: bench description,
# provisioning scripts, and measurement write-ups. Those are now scripts/ and documentation, and
# this file was none of them -- it is state the dashboard writes at runtime, so it belongs with the
# server that writes it. Carrying an existing lab across is one
# `mv env/registry.json dashboard/registry.json`.
REGISTRY_PATH = pathlib.Path(
    os.environ.get("DETERMINISM_LAB_REGISTRY")
    or pathlib.Path(__file__).resolve().parents[1] / "registry.json")

_registry_lock = threading.Lock()
PHYSICAL_EVIDENCE_ROOT = REPO_ROOT / "results" / "readiness" / "physical"
MAX_PHYSICAL_EVIDENCE_BYTES = 4 * 1024 * 1024


def registry_file_lock(timeout=10.0, retry=0.05):
    """Cross-process, crash-releasing registry mutation lock shared with labctl."""
    return RegistryFileLock(
        REGISTRY_PATH, timeout=float(timeout), poll_interval=float(retry))


@dataclass
class GreenContext:
    """K3's realizable SM geometry for this GPU.

    `step` and `min` define the platform slider.  They intentionally do not promise that every
    requested split will activate: the CUDA driver and the application graph are the authority,
    and a rejected split is surfaced as a run failure with its device log left available.
    """
    total: int              # SMs on the device
    step: int               # slider granularity for this platform
    min: int                # smallest partition the slider offers
    default_critical: int   # selected by default, absent a kernel-specific reviewed choice
    note: str = ""


@dataclass
class PlatformFamily:
    """What a KIND of machine is. Reviewed, in git, one entry per platform.

    Keyed by SLUG (`igx-thor-t5000`), not by display name. A slug is stable when marketing
    changes its mind, safe in a filename or a URL, and unambiguous in a way "Mini" is not -- the
    Mini is an IGX Thor T5000, and "Mini" says nothing about which silicon that is.
    """

    label: str                                  # shown in the UI, e.g. "IGX Thor T5000 (Mini)"
    engine_arch: str                            # engine filename suffix: dgpu | igpu | gb10
    greenctx: Optional[GreenContext] = None     # None = K3 unavailable/unknown on this platform
    nbody_critical_sms: Optional[int] = None    # MEASURED floor; None = never swept here

    # Platform-appropriate workload sizes. NOT cosmetic: the N-body default of 32768 is a dGPU
    # number, and on a Thor iGPU it blows the frame budget so hard that every span inflates from
    # queueing (prep 1.1 ms -> 34.6 ms). A test using it would "fail" a healthy machine.
    bodies: int = 32768
    ai_size: int = 714

    # nvidia-smi index of the GPU the app runs on. NOT the CUDA ordinal: on the T7000
    # CUDA_VISIBLE_DEVICES=0 selects the dGPU, which nvidia-smi enumerates as 1.
    nvsmi_index: int = 0

    # ---- how to RECOGNISE this platform, strongest signal first ------------------------------
    #
    # A bare "thor" is never acceptable as a token. It appears in IGX Thor T7000, IGX Thor T5000,
    # and every Jetson AGX Thor (T5000/T4000/T3000/T2000) -- four platforms with wildly different
    # SM counts, so it would silently size a workload for the wrong one.
    #
    # Measured on this bench (see recognise() for how they are used):
    #
    #   host   dt/compatible board SKU   DMI product_name                      GPU
    #   T7000  p3740-0002                NVIDIA IGX Thor Developer Kit         RTX PRO 6000 + Thor
    #   T5000  p4071-0008                NVIDIA IGX Thor Developer Kit Mini    Thor
    #   Spark  (no device tree)          NVIDIA_DGX_Spark                      GB10

    # BOARD SKU from /proc/device-tree/compatible. The strongest signal by a distance: it is the
    # carrier board's part number, so it cannot collide, cannot be a prefix of another platform's,
    # and does not move when marketing renames the product. Present on any device-tree-booted
    # machine, which is every Tegra part.
    detect_sku: tuple = ()

    # DMI product_name (falling back to the device-tree model). Present EVERYWHERE, including
    # ACPI-booted machines like the Spark that have no device tree at all -- which is the reason
    # this tier exists. Matched as a lowercased substring, longest wins, because the T5000's
    # string CONTAINS the T7000's as a prefix.
    detect_product: tuple = ()

    # GPU name. Last resort, and the rule for putting a token here is strict:
    #
    #     ONLY silicon that ships in EXACTLY ONE platform.
    #
    # A GPU identifies silicon, not a board, so a token that is merely *typical* of a platform will
    # confidently mislabel every other machine carrying the same card. That is not hypothetical:
    # "rtx pro 6000" used to be listed here for the T7000, and an x86 workstation with that card was
    # registered as an IGX Thor -- inheriting its 188-SM green-context geometry, its PREEMPT_RT
    # assumption and its engine architecture, none of which were true.
    #
    # GB10 qualifies: it ships in the DGX Spark and nothing else. An RTX PRO 6000 goes in
    # workstations, servers and the T7000 alike, so it can never name a family on its own. A real
    # IGX Thor is identified by its board SKU or product string anyway -- both are always present
    # on it -- so nothing is lost by leaving it out, and returning None for an unknown x86 box is
    # the correct answer rather than a degraded one.
    detect_gpu: tuple = ()


# ---------------------------------------------------------------------------------------------
# SENSOR CHARACTER. In git, reviewed, keyed by sensor -- not by host and not by platform.
#
# What image controls a sensor has, and what its register values MEAN, is a property of the
# sensor. It does not belong in the registry (which is per host and unreviewed) and it does not
# belong in JavaScript (where a measured fact would be a magic number in a dropdown).
#
# Only one entry today, because the code hardcodes NativeImx274Sensor. That is exactly why this
# table exists in this shape: adding a second sensor should be an entry here plus a factory
# branch, not a UI rewrite. The UI renders whatever this says.
SENSORS = {
    "imx274": {
        "label": "Sony IMX274",
        # MEASURED on the bench, not inferred for other sensors; the active user contract is in
        # See the benchmark skill's request contract, "Holoscan Sensor Bridge".
        #
        # The register pairs up: odd values are identical to the even below them, so brightness is
        # 2^floor(value/2). Only the values that DO something are offered; listing 3 next to 2
        # would be offering a control that changes nothing.
        "digital_gain": {
            "label": "Digital gain",
            "options": [[0, "×1 — sensor floor"], [2, "×2"], [4, "×4 (default)"]],
            "default": 4,
            "note": "A whole-frame multiply. The first thing to turn DOWN when a lit scene is "
                    "blown out. Measured: every step of two doubles brightness, and 0 is already "
                    "unity -- nothing darker is available here.",
        },
        # NOT offered as a dropdown. These are continuous register values whose useful range
        # depends on the mode's line time, and inventing a set of "good" values would be
        # presenting a guess as a measurement. Left to the CLI until somebody measures them the
        # way digital gain was measured.
        "exposure": {"label": "Exposure", "cli_only": True},
        "analog_gain": {"label": "Analog gain", "cli_only": True},
    },
}


# ---------------------------------------------------------------------------------------------
# PLATFORM CHARACTER. In git. Every number here has a reason, and several took hours to get.
# ---------------------------------------------------------------------------------------------
FAMILIES = {
    "igx-thor-t7000": PlatformFamily(
        label="IGX Thor T7000",
        engine_arch="dgpu",
        greenctx=GreenContext(
            total=188, step=4, min=4, default_critical=16,
            note="RTX PRO 6000 dGPU.",
        ),
        # Reviewed T7000 sweep (188 SMs, 2000 samples/point): N-Body needs ~47 SMs and gains
        # nothing measurable above it, while 16 costs 2x even at 16k bodies and ~6x from 64k up.
        # ROI is flat across the whole range, so it keeps the 16 default -- genuinely free, and it
        # leaves the most for the antagonist.
        nbody_critical_sms=47,
        bodies=32768, ai_size=714,
        nvsmi_index=1,
        detect_sku=("p3740-0002",),
        detect_product=("nvidia igx thor developer kit",),
        # NO detect_gpu. The RTX PRO 6000 used to be listed, on the reasoning that the dGPU is the
        # one thing a T5000 does not have -- true, and beside the point: plenty of machines that are
        # not IGX Thor at all have that card. It made every x86 workstation with one register as a
        # T7000. See the detect_gpu comment on PlatformFamily for the rule.
    ),
    "igx-thor-t5000": PlatformFamily(
        label="IGX Thor T5000 (Mini)",
        engine_arch="igpu",
        greenctx=GreenContext(
            total=20, step=2, min=2, default_critical=4,
            note="Thor iGPU.",
        ),
        # An eighth of the T7000's body count and well under half its AI resolution: the Thor iGPU
        # is a fundamentally smaller device, and the dGPU numbers do not stress it, they queue it.
        bodies=8192, ai_size=294,
        detect_sku=("p4071-0008",),
        detect_product=("nvidia igx thor developer kit mini",),
    ),
    "dgx-spark": PlatformFamily(
        label="DGX Spark",
        engine_arch="gb10",
        greenctx=GreenContext(
            total=48, step=4, min=4, default_critical=16,
            note="GB10 exploratory Green Context slider; runtime activation is authoritative.",
        ),
        bodies=16384, ai_size=294,
        # No device tree on this one, so DMI is what identifies it. P4242 is its board.
        detect_product=("nvidia_dgx_spark", "dgx spark", "p4242"),
        detect_gpu=("gb10",),
    ),
}

# What a machine we do not recognise gets. K3 OFF (we have no realizable geometry, and guessing
# one produces a split that dies at graph activation) and the smallest sizing we use anywhere, so
# a new box under-loads rather than reporting inflated spans that look like a defect.
UNKNOWN_FAMILY = PlatformFamily(label="Unknown platform", engine_arch="unknown",
                                greenctx=None, nbody_critical_sms=None,
                                bodies=8192, ai_size=294)

AI_MODELS = descriptor_catalog.ai_model_ids()


def _resolve_address(alias):
    """Late import so this module stays importable without control (and its ssh dependency).

    platform_profile is imported by low-dependency controller and dashboard paths; it must not drag in the
    device-control layer just to read a host list.
    """
    try:
        import control
        return control.resolve_address(alias)
    except Exception:      # noqa: BLE001 - a display nicety must never break a profile lookup
        return alias


@dataclass
class HostEntry:
    """IDENTITY AND CABLING. Lives in registry.json; the UI may write this."""
    host_id: int
    name: str                        # what the operator calls it; shown on the tab, editable
    alias: str                       # ssh alias or host; how the aggregator reaches it
    family: str                      # key into FAMILIES
    # What is CABLED: roce (sensor bridge) | v4l2 (USB webcam) | sim (nothing -- synthetic frames).
    #
    # "sim" is the answer for a machine with no sensor at all, which is most machines someone is
    # evaluating. It is never inferred: a host that quietly measured manufactured frames instead of
    # its camera would produce numbers that look entirely real, so this has to be set deliberately.
    source: str = "roce"
    hsb_ip: Optional[str] = None     # sensor-bridge address, where one is attached
    expander: Optional[int] = None   # I2C expander configuration; WRONG VALUE = silent no frames
    has_display: bool = True         # fallback only; probed at run time
    results_dir: str = "~/determinism-lab/results"

    # USB webcam front-end (source == "v4l2"). These were run_app.sh env defaults that nobody set,
    # so a machine's capture mode was whatever the launcher happened to hardcode. They belong here
    # for the same reason hsb_ip does: it is what this machine is cabled to, and it differs per
    # camera. MJPG rather than YUYV is not cosmetic -- the C615 does 1920x1080 at 30 fps in MJPG
    # and at 5 in YUYV, so the wrong one silently makes the webcam the slowest stage measured.
    video_device: str = "/dev/video0"
    video_width: int = 1920
    video_height: int = 1080
    video_format: str = "MJPG"
    video_fps: float = 30.0
    # Digest only; raw serial/topology facts never leave the measured target.
    video_endpoint_fingerprint_sha256: Optional[str] = None
    # Sensor-bridge ingest, used only when source == "roce".
    #   auto     resolve on the device to the fastest it can actually do now. The default, and why
    #            cabling an RDMA NIC needs no rebuild.
    #   roce     RDMA straight into GPU memory
    #   sockets  the same frames over ordinary UDP sockets
    #   coe      Camera-over-Ethernet. Selectable but never automatic: on this bench the bridge
    #            has never emitted a CoE frame.
    # Stored here so a machine comes back to the ingest it was left on. It used to reset to `auto`
    # on every page load, which meant a deliberate choice of `sockets` survived exactly as long as
    # the browser tab did.
    hsb_transport: str = "auto"
    # Which sensor is on the bridge, as a key into SENSORS. One value today because the app
    # hardcodes IMX274; stored per host rather than assumed so a second sensor is a registry edit
    # and a factory branch, not a UI change.
    sensor: str = "imx274"
    # Sensor image controls, stored per host because they describe THIS camera in THIS room --
    # the light on the bench is not a property of the platform. -1 = leave the sensor mode's
    # default; digital gain defaults to 4 because that is what bring-up has always applied.
    hsb_digital_gain: int = 4
    hsb_exposure: int = -1
    hsb_analog_gain: int = -1
    # Synthetic front-end settings, used only when source == "sim". Two axes: how much data, and
    # what carries it. Stored per host rather than per run because they describe how this machine
    # is being STOOD IN FOR -- the same role hsb_ip/expander play for a machine with a real bridge.
    #   sim_transport  memory | pcie | udp | tcp
    #   sim_bytes      payload size; overrides sim_height when non-zero
    sim_transport: str = "memory"
    sim_width: int = 1920
    sim_height: int = 1080
    sim_bytes: int = 0
    sim_fps: float = 60.0
    # Bytes per datagram/write on the udp|tcp transports. 0 = the whole frame in one piece.
    # A third axis alongside size and transport, and the one that decides whether the span is
    # dominated by per-syscall overhead or per-byte cost.
    sim_chunk: int = 8192

    # What the board called ITSELF when it was probed (DMI product_name, or the device-tree
    # model). Recorded because it is the best display name we have for a platform we do NOT
    # recognise: "NVIDIA Jetson AGX Thor T4000" is far more use on a chip than "Unknown", and it
    # is the machine's own answer rather than something anyone typed. For a family we DO know,
    # the curated label wins -- it is shorter and fits the chip -- and this shows in the tooltip.
    reported_product: str = ""

    # Has this machine been BROUGHT UP -- source synced, cmake configured, apps built, engines
    # built for its architecture, PTP running where there is a bridge?
    #
    # False for anything just onboarded, and the dashboard shows that host an empty pane saying
    # so rather than a full set of controls that would all fail. Bringing a device up is a dozen
    # steps across several skills; the assumption is that an operator onboards it here and then
    # sets it up with agents, so the UI's job is to say which state it is in, not to pretend.
    #
    # Flipped to True automatically the first time real records arrive from it -- data IS the
    # proof of setup, and a flag someone has to remember to clear is a flag that lies.
    setup_complete: bool = False
    # Stable lab identity. host_id is only the one-byte slot used by the v3 wire format and may be
    # recycled; target_fingerprint_sha256 separately binds this logical identity to hardware.
    # Kept after every legacy field so old positional constructors remain source-compatible.
    device_uuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    # Component readiness replaces the old all-or-nothing setup flag. Values are JSON objects so
    # onboarding can add checks without a registry schema migration. `setup_complete` remains as a
    # compatibility alias for older browser builds and is derived when readiness changes.
    readiness: dict = field(default_factory=dict)
    # SHA-256 over target-local machine-id plus optional DMI UUID. Raw hardware identifiers never
    # leave the target. An alias edit retains this expected value and therefore cannot silently
    # repoint a ready registry row at another physical machine.
    target_fingerprint_sha256: Optional[str] = None
    # User intent is distinct from the resolved native launcher source above. ``auto`` may resolve
    # differently after a later capability probe; explicit choices must remain fail-closed.
    # Kept last so historical positional HostEntry constructors remain source-compatible.
    source_preference: str = "auto"


# Seed used the first time the registry file does not exist. Not a source of truth -- once the
# file exists it wins, because an operator may have renamed or re-cabled something.
#
# DELIBERATELY EMPTY. It used to seed three entries describing the bench this was developed on,
# complete with their ssh aliases and setup_complete=True, and that was wrong in two ways for
# anyone who is not us:
#
#   - it published our host aliases, which belong in a gitignored registry and nowhere else;
#   - functionally worse, a fresh clone came up claiming three machines were already built and
#     measuring. They do not exist on that person's desk, every one of them shows unreachable,
#     and the Home page's whole onboarding path -- "nothing is registered yet, here is how to add
#     a device" -- was unreachable because the lab was never empty.
#
# An empty seed is also the honest default: the dashboard genuinely knows nothing about a machine
# until someone registers it.
DEFAULT_HOSTS = []

# Display names that used to be the family key, before slugs. A registry written by an older
# build stores these; map them forward rather than silently demoting those hosts to "unknown"
# and losing their green-context geometry.
_LEGACY_FAMILY_KEYS = {
    "IGX Thor T7000": "igx-thor-t7000",
    "IGX Thor Mini": "igx-thor-t5000",
    "DGX Spark": "dgx-spark",
}


@dataclass
class PlatformProfile:
    """A host RESOLVED against its family: identity + character, for consumers.

    Everything downstream reads this, so the split above stays an implementation detail of the
    lab description rather than something the dashboard and the smoke test each have to know.
    """
    host_id: int
    device_uuid: str
    target_fingerprint_sha256: Optional[str]
    name: str
    alias: str
    device_family: str          # LABEL, for display
    family_slug: str            # stable key into FAMILIES, for the Settings dropdown
    results_dir: str
    source: str
    greenctx: Optional[GreenContext]
    nbody_critical_sms: Optional[int]
    engines: dict
    hsb_ip: Optional[str]
    expander: Optional[int]
    nvsmi_index: int
    bodies: int
    ai_size: int
    has_display: bool
    known_family: bool
    reported_product: str
    setup_complete: bool
    readiness: dict
    video_device: str
    video_width: int
    video_height: int
    video_format: str
    video_fps: float
    hsb_transport: str          # sensor-bridge ingest; meaningful only when source == "roce"
    sensor: str
    hsb_digital_gain: int
    hsb_exposure: int
    hsb_analog_gain: int
    # Synthetic front-end settings; meaningful only when source == "sim".
    sim_transport: str
    sim_width: int
    sim_height: int
    sim_bytes: int
    sim_fps: float
    sim_chunk: int

    def sim_geometry(self) -> tuple:
        """(width, height, bytes) the synthetic source will ACTUALLY produce.

        The same rule src/capture/synthetic_source.cpp resolve_sim_geometry() applies: sim_bytes
        wins and the height is derived, rounded up to a whole row so the frame stays a real image.
        Mirrored here rather than left to the device because the UI has to label a chart before any
        run exists, and a label that disagrees with the payload is how a transport study gets a
        wrong x-axis. dashboard/tests/test_sim_geometry.py pins both against one table.
        """
        w = self.sim_width or 1920
        h = self.sim_height or 1080
        if self.sim_bytes > 0:
            row = w * 4
            h = max(1, -(-self.sim_bytes // row))   # ceil-divide
        return w, h, w * h * 4

    def ui_dict(self) -> dict:
        """The subset the browser needs, so index.html carries no per-host table of its own."""
        return {
            "device_uuid": self.device_uuid,
            "name": self.name,
            "alias": self.alias,
            # The resolved address, so Settings can show an IP rather than "IP: mini". Derived at
            # serve time from ssh config, never written back -- see control.resolve_address.
            "address": _resolve_address(self.alias),
            "device_family": self.device_family,
            "family_slug": self.family_slug,
            "known_family": self.known_family,
            "has_display": self.has_display,
            "setup_complete": self.setup_complete,
            "readiness": dict(self.readiness),
            "reported_product": self.reported_product,
            "source": self.source,
            # CABLING, edited from the Source row on the Hosts page. Sent for every host and read
            # only where source == "roce"; a webcam host carries two nulls and no behaviour.
            #
            # `expander` differs per CAMERA and fails completely silently when wrong -- link up,
            # PTP converged, receiver started, zero frames -- so the UI needs the stored value in
            # order to show it next to the bridge it belongs to, rather than leaving it somewhere
            # a re-cabling operator will not look.
            "hsb_ip": self.hsb_ip,
            "expander": self.expander,
            # The bridge's ingest, stored per host like the two above. It used to have no home at
            # all: the browser seeded it to "auto" on every load, so choosing `sockets` lasted
            # exactly as long as the tab did and the next Run silently went back to auto.
            "hsb_transport": self.hsb_transport,
            # The sensor's own controls, plus WHAT IT SUPPORTS. The options travel with the value
            # so the browser never has to know what an IMX274 gain register means -- swapping the
            # sensor changes this dict and the panel follows.
            "sensor": {"id": self.sensor,
                       "spec": SENSORS.get(self.sensor, {}),
                       "digital_gain": self.hsb_digital_gain,
                       "exposure": self.hsb_exposure,
                       "analog_gain": self.hsb_analog_gain},
            "video": {"device": self.video_device, "width": self.video_width,
                      "height": self.video_height, "format": self.video_format,
                      "fps": self.video_fps},
            # Sent for every host, read only where source == "sim". The browser needs the ACHIEVED
            # geometry to label the flow diagram and the transport row, and computing it here keeps
            # the rule in one place instead of a second copy in JavaScript -- the split that made
            # K3 a silent no-op on the Mini.
            "sim": {"transport": self.sim_transport, "fps": self.sim_fps,
                    "width": self.sim_geometry()[0], "height": self.sim_geometry()[1],
                    "bytes": self.sim_geometry()[2], "chunk": self.sim_chunk},
            "nbody_critical_sms": self.nbody_critical_sms,
            "nvsmi_index": self.nvsmi_index,
            "models": sorted(self.engines.keys()),
            "greenctx": asdict(self.greenctx) if self.greenctx else None,
            "capabilities": {
                "greenctx": self.greenctx is not None,
                "nvsmi_index": self.nvsmi_index,
                "applications": dict((self.readiness or {}).get("applications") or {}),
                "distributed_built": (self.readiness or {}).get("distributed_built"),
                "rt_kernel": (self.readiness or {}).get("rt_kernel"),
            },
        }


def _resolve(entry: HostEntry) -> PlatformProfile:
    slug = _LEGACY_FAMILY_KEYS.get(entry.family, entry.family)
    known = slug in FAMILIES
    fam = FAMILIES.get(slug, UNKNOWN_FAMILY)
    # Engine paths are DERIVED from a validated architecture target rather than typed per host.
    # Qualified families use their reviewed target. An experimental device has no family target,
    # but labctl records the explicit --gpu-target after it successfully builds engines; accepting
    # that safe token is what lets an onboarded unknown platform run AI without pretending it is a
    # qualified T7000/T5000/Spark.
    engine_target = fam.engine_arch if known else (entry.readiness or {}).get("engine_target")
    if not isinstance(engine_target, str) or not re.fullmatch(r"[A-Za-z0-9_.+\-]{1,80}",
                                                              engine_target):
        engine_target = None
    engines = ({m: f"/work/models/da3_{m}_{engine_target}.engine" for m in AI_MODELS}
               if engine_target else {})
    return PlatformProfile(
        host_id=entry.host_id, device_uuid=entry.device_uuid,
        target_fingerprint_sha256=entry.target_fingerprint_sha256,
        name=entry.name, alias=entry.alias,
        # The LABEL is what the UI shows; the slug is what the registry stores.
        #
        # For an unrecognised platform, prefer what the BOARD called itself over anything typed
        # or a bare "Unknown". A chip reading "NVIDIA Jetson AGX Thor T4000" tells you what you
        # are looking at even though we have no measured numbers for it; "Unknown" tells you
        # nothing and invites the guess that the machine is broken.
        device_family=(fam.label if known
                       else (entry.reported_product or entry.family or "Unknown platform")),
        family_slug=slug,
        results_dir=entry.results_dir, source=entry.source,
        greenctx=fam.greenctx, nbody_critical_sms=fam.nbody_critical_sms, engines=engines,
        hsb_ip=entry.hsb_ip, expander=entry.expander, nvsmi_index=fam.nvsmi_index,
        bodies=fam.bodies, ai_size=fam.ai_size, has_display=entry.has_display,
        known_family=known, reported_product=entry.reported_product,
        setup_complete=entry.setup_complete, readiness=dict(entry.readiness or {}),
        video_device=entry.video_device, video_width=entry.video_width,
        video_height=entry.video_height, video_format=entry.video_format,
        video_fps=entry.video_fps,
        hsb_transport=entry.hsb_transport, sensor=entry.sensor,
        hsb_digital_gain=entry.hsb_digital_gain, hsb_exposure=entry.hsb_exposure,
        hsb_analog_gain=entry.hsb_analog_gain,
        sim_transport=entry.sim_transport, sim_width=entry.sim_width,
        sim_height=entry.sim_height, sim_bytes=entry.sim_bytes, sim_fps=entry.sim_fps,
        sim_chunk=entry.sim_chunk,
    )


def _valid_uuid(value) -> bool:
    try:
        return str(uuid.UUID(str(value))) == str(value).lower()
    except (ValueError, TypeError, AttributeError):
        return False


def _physical_evidence_path(relative: str) -> pathlib.Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError("physical evidence path is absent")
    relative_path = pathlib.PurePosixPath(relative)
    if (relative_path.is_absolute() or not relative_path.parts
            or ".." in relative_path.parts):
        raise ValueError("physical evidence path is unsafe")
    unresolved = REPO_ROOT
    for part in relative_path.parts:
        unresolved /= part
        if unresolved.is_symlink():
            raise ValueError("physical evidence path must not traverse a symbolic link")
    candidate = unresolved.resolve()
    root = PHYSICAL_EVIDENCE_ROOT.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("physical evidence path escapes the private evidence root") from exc
    return candidate


def _refresh_physical_evidence_state(entry: HostEntry) -> bool:
    """Verify every active peripheral pointer independently and stale only the bad path."""
    readiness = dict(entry.readiness or {})
    sources = readiness.get("source_evidence")
    sources = sources if isinstance(sources, dict) else {}
    changed = False
    for source in ("hsb", "v4l2"):
        source_state = sources.get(source)
        source_state = source_state if isinstance(source_state, dict) else {}
        validation = source_state.get("validation")
        validation = validation if isinstance(validation, dict) else {}
        if validation.get("status") != "ready":
            continue
        reason = ""
        try:
            expected_environment = readiness_environment_sha256(readiness, source)
            if (validation.get("schema") != PHYSICAL_SOURCE_EVIDENCE_SCHEMA
                    or validation.get("policy") != PHYSICAL_SOURCE_POLICY
                    or validation.get("policy_version") != PHYSICAL_SOURCE_POLICY_VERSION):
                raise ValueError("physical evidence reference policy is unsupported")
            if validation.get("environment_sha256") != expected_environment:
                raise ValueError(
                    "current deployment identities differ from the validated environment")
            expected_sha = validation.get("evidence_sha256")
            if not isinstance(expected_sha, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", expected_sha):
                raise ValueError("physical evidence digest is malformed")
            path = _physical_evidence_path(validation.get("evidence_path"))
            if not path.is_file():
                raise ValueError("physical evidence artifact is missing or not a regular file")
            size = path.stat().st_size
            if size <= 0 or size > MAX_PHYSICAL_EVIDENCE_BYTES:
                raise ValueError("physical evidence artifact has an invalid size")
            payload = path.read_bytes()
            if len(payload) != size or len(payload) > MAX_PHYSICAL_EVIDENCE_BYTES:
                raise ValueError("physical evidence artifact changed while it was read")
            if hashlib.sha256(payload).hexdigest() != expected_sha:
                raise ValueError("physical evidence artifact checksum changed")
            evidence = json.loads(payload)
            if (not isinstance(evidence, dict)
                    or evidence.get("schema") != PHYSICAL_SOURCE_EVIDENCE_SCHEMA
                    or evidence.get("policy") != PHYSICAL_SOURCE_POLICY
                    or evidence.get("policy_version") != PHYSICAL_SOURCE_POLICY_VERSION
                    or evidence.get("qualification_policy_version")
                        != RESULT_QUALIFICATION_POLICY_VERSION
                    or evidence.get("catalog_sha256")
                        != canonical_sha256(descriptor_catalog.canonical_catalog())
                    or evidence.get("device_uuid") != entry.device_uuid
                    or evidence.get("source") != source
                    or evidence.get("target_fingerprint_sha256")
                        != entry.target_fingerprint_sha256
                    or evidence.get("environment_sha256") != expected_environment
                    or evidence.get("configuration_sha256")
                        != validation.get("configuration_sha256")
                    or evidence.get("created_at") != validation.get("validated_at")
                    or evidence.get("coverage") != validation.get("coverage")
                    or evidence.get("metric_scope") != validation.get("metric_scope")):
                raise ValueError("physical evidence artifact identity is inconsistent")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            reason = str(exc)
        if reason:
            invalidate_physical_source_validation(readiness, source, reason)
            sources = readiness.get("source_evidence") or {}
            changed = True
    # Do not manufacture physical-readiness summary fields while merely loading a
    # legacy/synthetic registry entry.  Once source validation exists (or the
    # summary fields already exist), keep the derived summary exact.
    has_physical_validation = any(
        isinstance((sources.get(source) or {}).get("validation"), dict)
        for source in ("hsb", "v4l2")
    ) if isinstance(sources, dict) else False
    has_physical_summary = (
        "qualification_scope" in readiness or "validated_sources" in readiness
    )
    if has_physical_validation or has_physical_summary:
        expected_scope = derive_qualification_scope(readiness)
        expected_validated = current_validated_sources(readiness)
        if (readiness.get("qualification_scope") != expected_scope
                or readiness.get("validated_sources") != expected_validated):
            readiness["qualification_scope"] = expected_scope
            readiness["validated_sources"] = expected_validated
            changed = True
    if changed:
        entry.readiness = readiness
    return changed


def _normalise_entry(raw: dict):
    """Return ``(HostEntry|None, migrated)`` for one persisted registry object."""
    if not isinstance(raw, dict):
        return None, False
    fields = {k: raw[k] for k in HostEntry.__dataclass_fields__ if k in raw}
    # An old registry predates both readiness and immutable identity. Preserve its operational
    # state, assign identity once, and immediately persist that migration before results can use it.
    fields.setdefault("setup_complete", True)
    migrated = False
    if not _valid_uuid(fields.get("device_uuid")):
        fields["device_uuid"] = str(uuid.uuid4())
        migrated = True
    if "readiness" in raw and not isinstance(fields.get("readiness"), dict):
        return None, False
    if "readiness" not in raw:
        fields["readiness"] = {
            "status": "legacy_ready" if fields["setup_complete"] else "not_started",
            "application_data": "ready" if fields["setup_complete"] else "unknown",
            "migrated_from_setup_complete": True,
        }
        migrated = True
    try:
        entry = HostEntry(**fields)
        migrated = _refresh_physical_evidence_state(entry) or migrated
        return entry, migrated
    except (TypeError, ValueError):
        return None, False


def _entry_validation_error(entry):
    """Return a precise persisted-registry error before values reach remote shell commands."""
    if not isinstance(entry.name, str) or not 1 <= len(entry.name.strip()) <= 60:
        return "name must contain 1..60 characters"
    try:
        entry.name.encode("utf-8")
    except UnicodeEncodeError:
        return "name must be valid UTF-8 text"
    if any(ord(character) < 32 or ord(character) == 127 for character in entry.name):
        return "name must not contain control characters"
    if (not isinstance(entry.family, str)
            or (entry.family and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}",
                                                  entry.family))):
        return "family is malformed"
    if not isinstance(entry.results_dir, str) or not re.fullmatch(
            r"[A-Za-z0-9_./~+\-]{1,512}", entry.results_dir):
        return "results_dir is not a shell-safe remote path"
    if entry.hsb_ip is not None:
        parts = str(entry.hsb_ip).split(".")
        if (len(parts) != 4 or any(not part.isdigit() or len(part) > 3
                                   or not 0 <= int(part) <= 255 for part in parts)):
            return "hsb_ip is not an IPv4 address"
    if entry.expander is not None and (type(entry.expander) is not int
                                       or not 0 <= entry.expander <= 7):
        return "expander must be an integer from 0 through 7"
    if not isinstance(entry.has_display, bool) or not isinstance(entry.setup_complete, bool):
        return "has_display/setup_complete must be booleans"
    if not isinstance(entry.readiness, dict):
        return "readiness must be an object"
    if entry.target_fingerprint_sha256 not in (None, "") and not re.fullmatch(
            r"[0-9a-f]{64}", str(entry.target_fingerprint_sha256)):
        return "target_fingerprint_sha256 must be 64 lowercase hex"
    if not isinstance(entry.reported_product, str) or len(entry.reported_product) > 120:
        return "reported_product must be a string of at most 120 characters"
    if not isinstance(entry.video_device, str) or not re.fullmatch(r"/dev/video\d+",
                                                                   entry.video_device):
        return "video_device must have the form /dev/videoN"
    if not isinstance(entry.video_format, str) or not re.fullmatch(r"[A-Za-z0-9]{1,4}",
                                                                   entry.video_format):
        return "video_format must be a one-to-four character FOURCC"
    if (entry.video_endpoint_fingerprint_sha256 not in (None, "")
            and not re.fullmatch(
                r"[0-9a-f]{64}", str(entry.video_endpoint_fingerprint_sha256))):
        return "video_endpoint_fingerprint_sha256 must be 64 lowercase hex"
    if entry.source_preference not in {"auto", "hsb", "v4l2", "synthetic"}:
        return "source_preference has an unsupported value"
    enums = {
        "hsb_transport": {"auto", "roce", "sockets", "coe"},
        "sensor": set(SENSORS),
        "sim_transport": {"memory", "pcie", "udp", "tcp"},
    }
    for key, allowed in enums.items():
        if getattr(entry, key) not in allowed:
            return f"{key} has an unsupported value"
    ranges = {
        "video_width": (32, 7680), "video_height": (32, 4320),
        "hsb_digital_gain": (0, 255), "hsb_exposure": (-1, 65535),
        "hsb_analog_gain": (-1, 65535), "sim_width": (64, 16384),
        "sim_height": (64, 16384), "sim_bytes": (0, 268435456),
        "sim_chunk": (0, 65467),
    }
    for key, (lower, upper) in ranges.items():
        value = getattr(entry, key)
        if type(value) is not int or not lower <= value <= upper:
            return f"{key} must be an integer between {lower} and {upper}"
    for key, (lower, upper) in {"video_fps": (1, 480), "sim_fps": (1, 1000)}.items():
        value = getattr(entry, key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)) or not lower <= float(value) <= upper:
            return f"{key} must be a finite number between {lower} and {upper}"
    return ""


def _load_unlocked() -> tuple:
    if not REGISTRY_PATH.exists():
        # The caller rechecks and writes while holding the cross-process lock. Writing here would
        # leave first-start initialization outside the same transaction used for every update.
        return list(DEFAULT_HOSTS), True
    try:
        raw = json.loads(REGISTRY_PATH.read_text(encoding="utf-8") or "[]")
    except (OSError, json.JSONDecodeError) as exc:
        # Never silently replace an unreadable registry with an empty lab. That would make every
        # device disappear and allow recycled host slots to be assigned to the wrong hardware.
        raise RuntimeError(f"registry {REGISTRY_PATH} is unreadable: {exc}") from exc
    if not isinstance(raw, list):
        raise RuntimeError(f"registry {REGISTRY_PATH} must contain a JSON array")
    out = []
    migrated = False
    host_ids = set()
    device_uuids = set()
    target_fingerprints = set()
    aliases = set()
    for index, r in enumerate(raw):
        entry, changed = _normalise_entry(r)
        if entry is None:
            raise RuntimeError(
                f"registry {REGISTRY_PATH} row {index} is not a valid host object; "
                "repair or restore the .bak file before starting the dashboard")
        if type(entry.host_id) is not int or not 1 <= entry.host_id <= 255:
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} has an invalid host_id")
        if entry.host_id in host_ids:
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} duplicates host_id "
                               f"{entry.host_id}")
        if entry.device_uuid in device_uuids:
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} duplicates device_uuid "
                               f"{entry.device_uuid}")
        if (not isinstance(entry.name, str) or not entry.name.strip()
                or not isinstance(entry.alias, str) or entry.alias.startswith("-")
                or len(entry.alias) > 255
                or not re.fullmatch(r"[A-Za-z0-9_.:@%+\-\[\]]+", entry.alias)):
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} has an invalid name/SSH alias")
        folded_alias = entry.alias.casefold()
        if folded_alias in aliases:
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} duplicates SSH alias "
                               f"{entry.alias!r}")
        if entry.source not in ("roce", "v4l2", "sim"):
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} has invalid source "
                               f"{entry.source!r}")
        validation_error = _entry_validation_error(entry)
        if validation_error:
            raise RuntimeError(f"registry {REGISTRY_PATH} row {index} is invalid: "
                               f"{validation_error}; repair or restore the .bak file")
        fingerprint = str(entry.target_fingerprint_sha256 or "")
        if fingerprint and fingerprint in target_fingerprints:
            raise RuntimeError(
                f"registry {REGISTRY_PATH} row {index} duplicates a physical target "
                "fingerprint; one device cannot have multiple host identities"
            )
        host_ids.add(entry.host_id)
        device_uuids.add(entry.device_uuid)
        if fingerprint:
            target_fingerprints.add(fingerprint)
        aliases.add(folded_alias)
        out.append(entry)
        migrated = migrated or changed
    return out, migrated


def _validate_registry_entries(entries) -> None:
    """Validate the complete in-memory candidate before any registry byte is replaced."""
    if not isinstance(entries, list) or not all(isinstance(entry, HostEntry) for entry in entries):
        raise RuntimeError("registry candidate must be a list of HostEntry objects")
    host_ids, device_uuids, target_fingerprints, aliases = set(), set(), set(), set()
    for index, entry in enumerate(entries):
        if type(entry.host_id) is not int or not 1 <= entry.host_id <= 255:
            raise RuntimeError(f"registry candidate row {index} has an invalid host_id")
        if entry.host_id in host_ids:
            raise RuntimeError(f"registry candidate duplicates host_id {entry.host_id}")
        if not _valid_uuid(entry.device_uuid) or entry.device_uuid in device_uuids:
            raise RuntimeError(f"registry candidate row {index} has an invalid/duplicate device_uuid")
        if (not isinstance(entry.alias, str) or entry.alias.startswith("-")
                or len(entry.alias) > 255
                or not re.fullmatch(r"[A-Za-z0-9_.:@%+\-\[\]]+", entry.alias)):
            raise RuntimeError(f"registry candidate row {index} has an invalid SSH alias")
        folded = entry.alias.casefold()
        if folded in aliases:
            raise RuntimeError(f"registry candidate duplicates SSH alias {entry.alias!r}")
        if entry.source not in ("roce", "v4l2", "sim"):
            raise RuntimeError(f"registry candidate row {index} has invalid source {entry.source!r}")
        error = _entry_validation_error(entry)
        if error:
            raise RuntimeError(f"registry candidate row {index} is invalid: {error}")
        fingerprint = str(entry.target_fingerprint_sha256 or "")
        if fingerprint and fingerprint in target_fingerprints:
            raise RuntimeError(
                "registry candidate duplicates a physical target fingerprint"
            )
        host_ids.add(entry.host_id)
        device_uuids.add(entry.device_uuid)
        if fingerprint:
            target_fingerprints.add(fingerprint)
        aliases.add(folded)


def load_registry() -> list:
    """Read registry.json, applying identity/readiness migrations transactionally."""
    with _registry_lock:
        entries, migrated = _load_unlocked()
        if migrated:
            with registry_file_lock():
                # Another process may have migrated or created it while we waited. Re-read inside
                # the lock so our migration never rolls back its newer registry generation.
                entries, migrated = _load_unlocked()
                if migrated:
                    _write(entries)
        return entries


def _write(entries) -> None:
    _validate_registry_entries(entries)
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        REGISTRY_PATH.parent.chmod(0o700)
    except OSError:
        pass
    payload = json.dumps([asdict(e) for e in entries], indent=2) + "\n"
    # Write-then-rename: the aggregator reads this on every /control, and a half-written file
    # would take the dashboard down for every host rather than just the one being edited.
    tmp = REGISTRY_PATH.with_name(REGISTRY_PATH.name + f".{os.getpid()}.tmp")
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = None
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if REGISTRY_PATH.exists():
            # One known-good previous generation is enough to recover a manually damaged registry.
            backup = REGISTRY_PATH.with_name(REGISTRY_PATH.name + ".bak")
            shutil.copy2(REGISTRY_PATH, backup)
            try:
                backup.chmod(0o600)
            except OSError:
                pass
        tmp.replace(REGISTRY_PATH)
        try:
            REGISTRY_PATH.chmod(0o600)
        except OSError:
            pass
    except Exception:
        if fd is not None:
            os.close(fd)
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(REGISTRY_PATH.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass  # directory fsync is unavailable on some Windows filesystems


def save_registry(entries) -> None:
    with _registry_lock:
        with registry_file_lock():
            _write(entries)


def mutate_registry(mutator):
    """Apply one registry read-modify-write under a single lock and return the callback result."""
    with _registry_lock:
        with registry_file_lock():
            entries, _migrated = _load_unlocked()
            result = mutator(entries)
            _write(entries)
            return result


def mark_application_data_ready(host_id: int, details=None,
                                expected_device_uuid: str | None = None) -> bool:
    """Record only what receiving valid records proves: one application data path works.

    Called when records first arrive. Idempotent and cheap to call repeatedly -- it returns early
    unless something actually changes, so the collector can call it without thinking about cost.

    Data is the right proof. A flag an operator has to clear by hand is a flag that eventually
    lies, and "the app ran and wrote records" is exactly the condition the empty-state is waiting
    on: it means the source synced, cmake configured, the binaries built and (on a bridge host)
    PTP converged.
    """
    changed = False

    def update(entries):
        nonlocal changed
        for entry in entries:
            if entry.host_id != host_id:
                continue
            if expected_device_uuid is not None and entry.device_uuid != expected_device_uuid:
                return
            readiness = dict(entry.readiness or {})
            if readiness.get("application_data") != "ready":
                readiness["application_data"] = "ready"
                # Compatibility only: old web builds use this to reveal controls. It no longer
                # means engines, both topologies, clock locks, and smoke tests have all passed.
                entry.setup_complete = True
                changed = True
            if details is not None and readiness.get("last_valid_run") != dict(details):
                readiness["last_valid_run"] = dict(details)
                changed = True
            entry.readiness = readiness
            return

    mutate_registry(update)
    return changed


def mark_setup_complete(host_id: int) -> bool:
    """Compatibility wrapper; new code should call :func:`mark_application_data_ready`."""
    return mark_application_data_ready(host_id)


def update_readiness(host_id: int, **checks) -> bool:
    """Atomically merge onboarding/probe readiness checks for one current device."""
    changed = False

    def update(entries):
        nonlocal changed
        for entry in entries:
            if entry.host_id == host_id:
                merged = dict(entry.readiness or {})
                before = dict(merged)
                merged.update(checks)
                entry.readiness = merged
                changed = merged != before
                return

    mutate_registry(update)
    return changed


def mark_runtime_repair_required(host_id: int, result: dict) -> bool:
    """Persist one failed idle runtime-integrity check without deleting historical evidence."""
    changed = False

    def update(entries):
        nonlocal changed
        for entry in entries:
            if entry.host_id != host_id:
                continue
            readiness = dict(entry.readiness or {})
            before = dict(readiness)
            readiness.update({
                "status": "repair_required",
                "runtime_integrity": dict(result.get("runtime_integrity") or {}),
                "repair_prompt": str(result.get("repair_prompt") or "")[:2000],
                "stale_reason": str(result.get("error") or "")[:1000],
            })
            invalidate_physical_validation(
                readiness,
                "managed runtime integrity failed; repair and requalify the physical source",
            )
            entry.readiness = readiness
            entry.setup_complete = False
            changed = readiness != before
            return

    mutate_registry(update)
    return changed


def record_physical_source_validation(host_id: int, expected_device_uuid: str,
                                      evidence: dict) -> dict:
    """Persist immutable evidence, then atomically install its bounded readiness reference."""
    if not _valid_uuid(expected_device_uuid):
        raise ValueError("expected device UUID is malformed")
    if not isinstance(evidence, dict) or evidence.get("schema") != (
            PHYSICAL_SOURCE_EVIDENCE_SCHEMA):
        raise ValueError("physical evidence schema is unsupported")
    source = evidence.get("source")
    if source not in {"hsb", "v4l2"}:
        raise ValueError("physical evidence source must be hsb or v4l2")
    if evidence.get("device_uuid") != expected_device_uuid:
        raise ValueError("physical evidence device UUID does not match the leased device")
    if (evidence.get("policy") != PHYSICAL_SOURCE_POLICY
            or evidence.get("policy_version") != PHYSICAL_SOURCE_POLICY_VERSION):
        raise ValueError("physical evidence policy is unsupported")
    if evidence.get("qualification_policy_version") != RESULT_QUALIFICATION_POLICY_VERSION:
        raise ValueError("physical evidence qualification policy is not current")
    if evidence.get("catalog_sha256") != canonical_sha256(
            descriptor_catalog.canonical_catalog()):
        raise ValueError("physical evidence descriptor catalog is not current")
    if not re.fullmatch(
            r"[0-9a-f]{64}", str(evidence.get("target_fingerprint_sha256") or "")):
        raise ValueError("physical evidence has no immutable target fingerprint")
    encoded = (json.dumps(evidence, indent=2, sort_keys=True, allow_nan=False) + "\n").encode(
        "utf-8")
    if len(encoded) > MAX_PHYSICAL_EVIDENCE_BYTES:
        raise ValueError("physical evidence exceeds the 4 MiB artifact limit")
    semantic_sha = canonical_sha256(evidence)
    relative_path = pathlib.PurePosixPath(
        "results", "readiness", "physical", expected_device_uuid, f"{semantic_sha}.json")
    artifact = _physical_evidence_path(relative_path.as_posix())
    atomic_write_json(artifact, evidence)
    payload = artifact.read_bytes()
    evidence_sha = hashlib.sha256(payload).hexdigest()
    relative = relative_path.as_posix()
    reference = validation_reference(
        evidence, evidence_path=relative, evidence_sha256=evidence_sha)

    updated = False

    def update(entries):
        nonlocal updated
        for entry in entries:
            if entry.host_id != host_id:
                continue
            if entry.device_uuid != expected_device_uuid:
                raise ValueError("host slot changed physical identity before readiness promotion")
            if evidence.get("target_fingerprint_sha256") != entry.target_fingerprint_sha256:
                raise ValueError("physical target fingerprint changed during validation")
            readiness = dict(entry.readiness or {})
            if readiness.get("status") != "ready" or not synthetic_smoke_ready(readiness):
                raise ValueError("current operational/synthetic readiness no longer passes")
            sources = readiness.get("source_evidence")
            sources = sources if isinstance(sources, dict) else {}
            source_state = sources.get(source)
            source_state = source_state if isinstance(source_state, dict) else {}
            detected = source_state.get("detection_status")
            if detected != "detected":
                raise ValueError("current physical source is no longer detected")
            if evidence.get("environment_sha256") != readiness_environment_sha256(
                    readiness, source):
                raise ValueError("current readiness identities changed during validation")
            apply_validation_reference(readiness, source, reference)
            entry.readiness = readiness
            updated = True
            return
        raise ValueError("validated host is no longer registered")

    mutate_registry(update)
    if not updated:
        raise ValueError("physical readiness reference was not installed")
    return {
        "source": source,
        "qualification_scope": derive_qualification_scope(
            profiles()[host_id].readiness),
        "evidence_path": relative,
        "evidence_sha256": evidence_sha,
        "reference": reference,
    }


def invalidate_physical_result_evidence(host_ids, reason: str) -> list[int]:
    """Fail closed before deleting result/raw generations used by readiness evidence.

    Immutable validation artifacts remain as audit records, but their registry pointers become
    stale so subsequent exports cannot present deleted raw captures as active readiness proof.
    """
    if (not isinstance(host_ids, (list, tuple, set, frozenset))
            or any(type(host_id) is not int or not 1 <= host_id <= 255 for host_id in host_ids)):
        raise ValueError("physical evidence invalidation requires valid host IDs")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("physical evidence invalidation requires a reason")
    wanted = set(host_ids)
    invalidated = []

    def update(entries):
        for entry in entries:
            if entry.host_id not in wanted:
                continue
            readiness = dict(entry.readiness or {})
            sources = readiness.get("source_evidence")
            sources = sources if isinstance(sources, dict) else {}
            active = any(
                isinstance(sources.get(source), dict)
                and isinstance(sources[source].get("validation"), dict)
                and sources[source]["validation"].get("status") == "ready"
                for source in ("hsb", "v4l2")
            )
            if not active:
                continue
            invalidate_physical_validation(readiness, reason.strip())
            entry.readiness = readiness
            invalidated.append(entry.host_id)

    mutate_registry(update)
    return sorted(invalidated)


def current_readiness_evidence(host_id: int) -> dict:
    """Return current readiness plus every independently verified peripheral artifact."""
    profile = profiles().get(host_id)
    if profile is None:
        return {}
    readiness = dict(profile.readiness or {})
    sources = readiness.get("source_evidence")
    sources = sources if isinstance(sources, dict) else {}
    evidence_by_source = {}
    evidence_bytes_by_source = {}
    for source in ("hsb", "v4l2"):
        source_state = sources.get(source)
        source_state = source_state if isinstance(source_state, dict) else {}
        validation = source_state.get("validation")
        validation = validation if isinstance(validation, dict) else {}
        if validation.get("status") != "ready":
            continue
        path = _physical_evidence_path(validation.get("evidence_path"))
        if not path.is_file():
            raise ValueError(f"{source} physical evidence is no longer a regular file")
        size = path.stat().st_size
        if size <= 0 or size > MAX_PHYSICAL_EVIDENCE_BYTES:
            raise ValueError(f"{source} physical evidence has an invalid size")
        payload = path.read_bytes()
        if len(payload) != size or len(payload) > MAX_PHYSICAL_EVIDENCE_BYTES:
            raise ValueError(f"{source} physical evidence changed while it was read")
        if hashlib.sha256(payload).hexdigest() != validation.get("evidence_sha256"):
            raise ValueError(f"{source} physical evidence changed after readiness was loaded")
        evidence = json.loads(payload)
        if not isinstance(evidence, dict) or evidence.get("source") != source:
            raise ValueError(f"{source} physical evidence identity is inconsistent")
        evidence_by_source[source] = evidence
        evidence_bytes_by_source[source] = payload
    return {
        "device_uuid": profile.device_uuid,
        "target_fingerprint_sha256": profile.target_fingerprint_sha256,
        "readiness": readiness,
        "physical_evidence_by_source": evidence_by_source,
        "physical_evidence_bytes_by_source": evidence_bytes_by_source,
        # Compatibility for callers predating independent multi-source readiness.
        "physical_evidence": evidence_by_source.get(readiness.get("selected_source")),
        "physical_evidence_bytes": evidence_bytes_by_source.get(
            readiness.get("selected_source")),
    }


def select_source_readiness(entry: HostEntry, selected_source: str) -> None:
    """Select one already-probed source without erasing independent source evidence."""
    if selected_source not in {"hsb", "v4l2", "synthetic"}:
        raise ValueError(f"unsupported selected source {selected_source!r}")
    readiness = dict(entry.readiness or {})
    if not readiness:
        return
    sources = readiness.get("source_evidence")
    sources = dict(sources) if isinstance(sources, dict) else {}
    sources["selected"] = selected_source
    readiness["selected_source"] = selected_source
    readiness["source_evidence"] = sources
    readiness["qualification_scope"] = derive_qualification_scope(readiness)
    readiness["validated_sources"] = current_validated_sources(readiness)
    entry.readiness = readiness


def invalidate_source_readiness(
    entry: HostEntry, reason: str, *, source: str, require_probe: bool = True,
) -> None:
    """Stale one changed peripheral while retaining every independent source path."""
    if source not in {"hsb", "v4l2"}:
        raise ValueError(f"unsupported physical source {source!r}")
    readiness = dict(entry.readiness or {})
    sources = readiness.get("source_evidence")
    sources = dict(sources) if isinstance(sources, dict) else {}
    current = sources.get(source)
    current = dict(current) if isinstance(current, dict) else {}
    validation = current.get("validation")
    validation = dict(validation) if isinstance(validation, dict) else {}
    if validation.get("status") == "ready":
        validation.update({"status": "stale", "stale_reason": reason})
    if validation:
        current["validation"] = validation
    current["smoke_status"] = "not_tested"
    if require_probe:
        current["detection_status"] = "needs_probe"
        removable = {
            "hsb": ("bridge_address", "camera_port"),
            "v4l2": (
                "configured_mode", "configured_mode_supported", "modes",
                "enumerated_devices", "capture_devices", "enumeration_bytes",
                "enumeration_sha256", "enumeration_complete",
                "endpoint_fingerprint_sha256",
            ),
        }[source]
        for key in removable:
            current.pop(key, None)
    sources[source] = current
    readiness["source_evidence"] = sources
    readiness["qualification_scope"] = derive_qualification_scope(readiness)
    readiness["validated_sources"] = current_validated_sources(readiness)
    readiness["stale_reason"] = reason
    entry.readiness = readiness


def profiles() -> dict:
    """host_id -> resolved PlatformProfile. Read fresh, so a UI edit lands without a restart."""
    return {e.host_id: _resolve(e) for e in load_registry()}


def recognise(probe: dict) -> Optional[str]:
    """Best-guess family slug from what a machine says about itself, or None.

    `probe` is what _ssh_probe collects: {"compatible", "product", "model", "gpus"}.

    STRONGEST SIGNAL FIRST, and each tier is only consulted if the one above found nothing:

      1. BOARD SKU from /proc/device-tree/compatible ("p4071-0008"). A part number: it cannot
         collide with another platform's, cannot be a prefix of one, and does not move when the
         product is renamed. This is what distinguishes a T7000 from a T5000, and what would
         distinguish Jetson AGX Thor T5000/T4000/T3000/T2000 from each other.
      2. PRODUCT NAME from DMI, or the device-tree model. Present even on ACPI-booted machines
         with no device tree at all -- the Spark has none, so this is the tier that identifies it.
      3. GPU NAME. Identifies silicon rather than a board, and several boards ship the same part,
         so it is a last resort.

    Tiers 2 and 3 take the LONGEST match rather than the first, and that is load-bearing: the
    T5000's product string ("NVIDIA IGX Thor Developer Kit Mini") CONTAINS the T7000's as a
    prefix, so a first-match scan would return whichever happened to be declared earlier.

    Returning None is a perfectly good answer. It means "we have no measured numbers for this
    platform" -- the host is still usable, with K3 off and conservative sizing.
    """
    compatible = (probe.get("compatible") or "").lower()
    product = f"{probe.get('product') or ''} {probe.get('model') or ''}".lower()
    gpus = (probe.get("gpus") or "").lower()

    for slug, fam in FAMILIES.items():
        if any(sku in compatible for sku in fam.detect_sku):
            return slug

    def longest(hay, attr):
        best, best_len = None, 0
        for slug, fam in FAMILIES.items():
            for token in getattr(fam, attr):
                if token in hay and len(token) > best_len:
                    best, best_len = slug, len(token)
        return best

    return longest(product, "detect_product") or longest(gpus, "detect_gpu")


def greenctx_split(host_id: int, critical: Optional[int] = None):
    """(critical, load) SM split for this host, or None where K3 is unavailable.

    The pair must sum to the device's real SM count: the UI derives "Rest" from the total, and the
    app rejects a split larger than the device -- which is how a host missing from the old table
    turned K3 into a silent no-op.
    """
    p = profiles().get(host_id)
    if not p or not p.greenctx:
        return None
    g = p.greenctx
    crit = critical if critical is not None else g.default_critical
    # ``min`` and ``step`` describe the convenient slider grid, not CUDA's acceptance
    # contract.  The adjacent numeric input deliberately permits exact exploratory requests;
    # the target runtime remains authoritative and a rejected split is reported as a failed run.
    if type(crit) is not int or not 1 <= crit < g.total:
        return None
    return (crit, g.total - crit)


class _ProfileView(dict):
    """`PROFILES` kept as a mapping so existing call sites read unchanged, but resolved LIVE.

    The dashboard's whole point is that a host can be added while it is running; a dict captured
    at import time would need a restart to see one.
    """

    def _now(self):
        return profiles()

    def __getitem__(self, k):
        return self._now()[k]

    def get(self, k, default=None):
        return self._now().get(k, default)

    def __contains__(self, k):
        return k in self._now()

    def __iter__(self):
        return iter(self._now())

    def __len__(self):
        return len(self._now())

    def items(self):
        return self._now().items()

    def keys(self):
        return self._now().keys()

    def values(self):
        return self._now().values()


PROFILES = _ProfileView()
