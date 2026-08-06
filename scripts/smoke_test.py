#!/usr/bin/env python3
"""
Determinism Lab smoke test: does every (platform x topology x feature) combination still
LAUNCH and PRODUCE THE MEASUREMENTS IT IS SUPPOSED TO?

Why this exists
---------------
Almost every defect found on this bench has been the same shape: a change validated on one
machine, silently wrong on another. A representative sample --

  * --load prefix-matched to --load-core, fatal only when a viewer flag followed it
  * prep-stamp and the AI channel present in the HSB compose path, absent in the V4L2 one
  * dynamic_input_dims hardcoded for DA3, breaking the one host with a static engine
  * the engine path defaulting to the T7000's dGPU engine on every host
  * distributed GPU selection excluding "Thor", fatal on the Thor-only host
  * an Xorg lookup that matched its own command line, visible only on a headless host

None of these were subtle once observed. They were invisible because nothing routinely ran
all the combinations. That is what this does, and it is deliberately dumb: launch, wait,
look at the bytes the app actually wrote, tear down.

What "pass" means
-----------------
For each case we assert the set of metrics that SHOULD carry samples does, and -- just as
importantly -- that spans which should NOT exist are absent. A run that quietly stops
measuring a configured source timestamp observation is a regression even though everything still
"works". Qualification and naming still follow the source-specific catalog policy.

Expectations are derived from PLATFORM CAPABILITY, never hardcoded per host, so onboarding a
new machine is one entry in HOSTS rather than edits scattered through the checks.

Usage
-----
  ./smoke_test.py                     # every host, every case
  ./smoke_test.py --hosts 2           # one host
  ./smoke_test.py --quick             # the cases that catch most regressions
  ./smoke_test.py --list              # show the matrix without running anything

Exit status is 0 only if every case passed, so it can gate a deploy.
"""

import argparse
import base64
import pathlib
import subprocess
import sys
import time
from dataclasses import dataclass, field

# Import the one record layout/validator used by the dashboard. A private struct here silently
# walked 56-byte v2 strides across 64-byte v3 records and manufactured a phantom AI span.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "dashboard" / "server"))
from metrics_wire import (  # noqa: E402
    RECORD, RECORD_SIZE, VERSION as WIRE_VERSION, validate_critical_record_sequence,
)


@dataclass
class Host:
    """One machine, described by CAPABILITY rather than by name.

    Adding a platform should be adding one of these and nothing else. If a check anywhere
    below needs `alias == "spark"`, that is a bug in the check, not a missing special case.
    """
    alias: str                 # ssh alias
    host_id: int
    # "hsb" (IMX274 over RoCE/sockets/CoE) | "v4l2" (USB webcam) | "sim" (synthetic frames)
    frontend: str
    has_display: bool          # FALLBACK only -- display presence is probed at run time, because
    #                            it is not a fixed property of the machine: the lab itself has a
    #                            control that stops the desktop to free the measurement GPU. A
    #                            static flag here reports a failure when an operator has
    #                            deliberately turned graphics off.
    env: dict = field(default_factory=dict)   # per-host launch environment
    # Platform-appropriate workload sizes. NOT cosmetic: the N-body default of 32768 is a
    # dGPU number, and on the Thor iGPU it blows the frame budget so hard that every span
    # inflates from queueing (prep 1.1 ms -> 34.6 ms). A smoke test using it would "fail"
    # a perfectly healthy machine.
    bodies: int = 32768
    ai_size: int = 714

    @property
    def has_source_timestamp(self) -> bool:
        # Source Timestamp->Memory needs a stamp taken before the frame reached this host. Webcam has
        # none. The sensor bridge has the FPGA's PTP stamp, and the synthetic source stamps its
        # own scheduled frame instant -- so a sim run that produces no transport span is a
        # failure, exactly as an HSB run would be.
        return self.frontend != "v4l2"

    @property
    def has_physical_sensor_readout(self) -> bool:
        # Synthetic tm is producer completion, deliberately not physical sensor readout.
        return self.frontend == "hsb"


# DERIVED from the one description per machine, not restated.
#
# This was a second hand-written table, overlapping the dashboard's in six fields. Two tables for
# one set of machines is how the pair drifts -- and a smoke test that disagrees with the dashboard
# about which engine or which expander a host uses reports failures the operator cannot reproduce
# from the UI, or passes a host the UI cannot start.
#
# The test matrix keeps its OWN dataclass, though. What a test needs to know (does this platform
# produce a transport span?) is not what the dashboard needs to know (what is the SM geometry?),
# and collapsing them would make each carry the other's fields. One source, two views.
from platform_profile import PROFILES  # noqa: E402


def _host_from_profile(host_id, p) -> Host:
    # run_app deliberately has no source-derived engine fallback: architecture/model identity must
    # come from the same platform profile as the plan itself.
    env = {"ENGINE": p.engines["DA3-BASE"], "AI_MODEL": "DA3-BASE"} if p.engines else {}
    if p.hsb_ip is not None:
        env["HOLOLINK_IP"] = p.hsb_ip
        env["EXPANDER"] = str(p.expander)
    return Host(alias=p.alias, host_id=host_id,
                # The dashboard says "roce"/"v4l2"/"sim" (which ingest); the test asks a coarser
                # question -- what KIND of front-end is this, i.e. should there be a t0.
                frontend={"v4l2": "v4l2", "sim": "sim"}.get(p.source, "hsb"),
                has_display=p.has_display, env=env, bodies=p.bodies, ai_size=p.ai_size)


HOSTS = {hid: _host_from_profile(hid, p) for hid, p in PROFILES.items()}


@dataclass
class Case:
    name: str
    load: bool = False
    cam: bool = False
    depth: bool = False
    distributed: bool = False
    knobs: str = ""
    kernel: str = "nbody"
    cold: bool = False        # full FPGA reset + PTP convergence (slow); most cases run warm
    quick: bool = False       # part of the --quick subset

    def flags(self) -> list:
        f = []
        if self.load:
            f.append("--load")
        if self.cam:
            f.append("--show-camera")
        if self.depth:
            f.append("--show-depth")
        return f


CASES = [
    Case("baseline",            quick=True),
    Case("cold-start",          cold=True),
    Case("load",                load=True, quick=True),
    Case("load+cam",            load=True, cam=True),
    Case("load+cam+depth",      load=True, cam=True, depth=True, quick=True),
    Case("knobs+load",          load=True, knobs="k1,k2,k3"),
    Case("dist+load",           load=True, distributed=True, quick=True),
    Case("dist+load+viewers",   load=True, cam=True, depth=True, distributed=True, quick=True),
]


def sh(alias, command, timeout=180):
    """Run a command on a host. Returns (rc, stdout+stderr)."""
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias, command],
            capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.SubprocessError as e:
        return 255, f"ssh failed: {e}"


def expected_spans(host: Host, case: Case) -> set:
    """Which measurements MUST carry samples for this host and case."""
    spans = {"host_path", "prep", "compute"}  # full comparison path + tf diagnostics
    if host.has_source_timestamp:
        spans.add("transport")
    if host.has_physical_sensor_readout:
        spans.add("readout")
    if case.load:
        spans.add("ai")                  # topology-local accepted AI work
    return spans


def has_display_now(alias) -> bool:
    """Is there an X server on this host RIGHT NOW?

    Probed rather than assumed. Graphics is host state the dashboard can toggle -- stopping the
    desktop is one of the things the lab measures the effect of -- so a machine that had a
    display an hour ago may legitimately not have one now. The launcher already drops the viewer
    flags in that case and measures anyway; the test needs to agree with it rather than call it
    a regression.
    """
    rc, out = sh(alias, 'ls /tmp/.X11-unix/ 2>/dev/null | head -1', timeout=30)
    return rc == 0 and bool(out.strip())


def viewers_possible(host: Host, case: Case) -> bool:
    """A host with no display legitimately ignores the viewer flags; that is not a failure."""
    if not (case.cam or case.depth):
        return True
    return has_display_now(host.alias) if host.has_display else False


def launch(host: Host, case: Case) -> str:
    env = {
        "SOURCE": host.frontend if host.frontend in ("v4l2", "sim") else "roce",
        "HOST_ID": str(host.host_id),
        "GPU": "0",
        "SKIP_RESET": "" if case.cold else "1",
        "KNOBS": case.knobs,
        "KERNEL": case.kernel,
        "BODIES": str(host.bodies),
        "AI_SIZE": str(host.ai_size),
        "DISTRIBUTED": "1" if case.distributed else "",
        "MPS": "",
    }
    env.update(host.env)
    env_s = " ".join(f"{k}={v}" for k, v in env.items())
    flags = " ".join(case.flags())
    return f"{env_s} bash ~/determinism-lab/scripts/run_app.sh start {flags}"


def newest_run(alias):
    """Path of the newest run .bin, or '' if none."""
    rc, out = sh(alias, "ls -t ~/determinism-lab/results/run_*.bin 2>/dev/null | head -1")
    return out.strip() if rc == 0 else ""


def read_spans(alias, path, frontend, n_records=200):
    """Read the tail of a metrics file and report which spans actually carry data.

    Looking at the BYTES THE APP WROTE, rather than at the dashboard, is deliberate: it
    tests the device-side stack on its own, so a smoke failure is never ambiguous between
    "the app is broken" and "the aggregator is broken".
    """
    # Refuse a run this script cannot parse, instead of reinterpreting its bytes. The
    # sidecar records the version the APP wrote; a mismatch means one of the two is stale.
    sc = path[:-4] + ".json"
    _rc, ver = sh(alias, f"python3 -c \"import json;"
                         f"print(json.load(open('{sc}'))['wire_version'])\" 2>/dev/null || true")
    ver = (ver or "").strip()
    if ver.isdigit() and int(ver) != WIRE_VERSION:
        raise RuntimeError(
            f"run is wire v{ver}, this script speaks v{WIRE_VERSION} -- rebuild the app on "
            f"the device, or update RECORD in smoke_test.py. Refusing to misread it.")
    nbytes = n_records * RECORD_SIZE
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", alias,
                        f"tail -c {nbytes} {path} | base64"],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        return set(), 0
    try:
        blob = base64.b64decode(p.stdout)
    except Exception:
        return set(), 0
    if len(blob) % RECORD_SIZE:
        return set(), 0
    unpacked = [RECORD.unpack_from(blob, i) for i in range(0, len(blob), RECORD_SIZE)]
    try:
        records = validate_critical_record_sequence(unpacked)
    except ValueError:
        return set(), 0
    count = len(records)
    spans = set()
    for _, t0, t1, tf, t2, _ai, _, tm in records:
        if t0 > 0 and t1 > 0:
            spans.add("transport")
        if frontend == "hsb" and t0 > 0 and tm >= t0:
            spans.add("readout")
        if t1 > 0 and t2 > t1:
            spans.add("host_path")
        if tf > 0 and t1 > 0 and tf > t1:
            spans.add("prep")
        if t2 > 0 and tf > 0 and t2 > tf:
            spans.add("compute")
    return spans, count


def read_ai_stream(alias, host_id, n_records=200):
    """The AI branch writes its own file in both topologies; critical records never borrow its
    latest duration. Checking only the run file would therefore report a false 'ai missing'."""
    path = f"~/determinism-lab/results/ai_host{host_id}.bin"
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", alias,
                        f"tail -c {n_records * RECORD_SIZE} {path} 2>/dev/null | base64"],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0 or not p.stdout.strip():
        return False
    try:
        blob = base64.b64decode(p.stdout)
    except Exception:
        return False
    for i in range(len(blob) // RECORD_SIZE):
        if RECORD.unpack_from(blob, i * RECORD_SIZE)[5] > 0:
            return True
    return False


def roles_active(alias, distributed):
    units = ["dist-critical", "dist-ai", "dist-cam", "dist-depth"] if distributed else ["critical-path"]
    rc, out = sh(alias, "; ".join(f"printf '%s ' $(systemctl is-active {u} 2>/dev/null)"
                                  for u in units))
    return dict(zip(units, out.split()))


def run_case(host: Host, case: Case, settle: int, verbose: bool):
    """Returns (ok, detail)."""
    sh(host.alias, "bash ~/determinism-lab/scripts/run_app.sh stop", timeout=120)
    time.sleep(3)
    before = newest_run(host.alias)

    rc, out = sh(host.alias, launch(host, case), timeout=240)
    if rc != 0:
        return False, f"launch failed rc={rc}: {out.strip().splitlines()[-1] if out.strip() else ''}"

    # Wait for a NEW run file that has actually accumulated samples. Cold starts pay the
    # FPGA reset + PTP convergence, so they get a much longer budget.
    deadline = time.time() + (240 if case.cold else settle)
    path, count = "", 0
    while time.time() < deadline:
        time.sleep(5)
        path = newest_run(host.alias)
        if path and path != before:
            _, count = read_spans(host.alias, path, host.frontend, 50)
            if count >= 30:
                break
    if not path or path == before:
        return False, "no new run file appeared"
    if count < 30:
        return False, f"run file has only {count} records"

    # Let it stabilise, then look at a decent sample.
    time.sleep(8)
    spans, count = read_spans(host.alias, path, host.frontend, 400)
    if case.load and read_ai_stream(host.alias, host.host_id):
        spans.add("ai")

    active = roles_active(host.alias, case.distributed)
    dead = [u for u, s in active.items() if s != "active"]
    # Viewer roles are only expected when this host can actually present.
    if case.distributed:
        want_units = ["dist-critical"]
        if case.load:
            want_units.append("dist-ai")
        if viewers_possible(host, case):
            if case.cam:
                want_units.append("dist-cam")
            if case.depth and case.load:
                want_units.append("dist-depth")
        dead = [u for u in want_units if active.get(u) != "active"]

    want = expected_spans(host, case)
    missing = want - spans
    unexpected = spans - want

    problems = []
    if dead:
        problems.append("dead roles: " + ",".join(dead))
    if missing:
        problems.append("missing spans: " + ",".join(sorted(missing)))
    if unexpected:
        problems.append("unexpected spans: " + ",".join(sorted(unexpected)))

    detail = f"n={count} spans={{{','.join(sorted(spans))}}}"
    if verbose:
        detail += f" units={active}"
    return (not problems), (detail if not problems else "; ".join(problems) + f"  ({detail})")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hosts", default="1,2,3", help="comma-separated host ids")
    ap.add_argument("--cases", default="", help="comma-separated case names (default: all)")
    ap.add_argument("--quick", action="store_true", help="only the high-yield cases")
    ap.add_argument("--settle", type=int, default=90, help="seconds to wait for samples")
    ap.add_argument("--list", action="store_true", help="print the matrix and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--keep-running", action="store_true",
                    help="leave the last case running instead of stopping it")
    args = ap.parse_args()

    host_ids = [int(h) for h in args.hosts.split(",") if h.strip()]
    cases = CASES
    if args.quick:
        cases = [c for c in cases if c.quick]
    if args.cases:
        wanted = {c.strip() for c in args.cases.split(",")}
        cases = [c for c in cases if c.name in wanted]

    if args.list:
        for hid in host_ids:
            h = HOSTS[hid]
            print(f"\nhost {hid} ({h.alias}): frontend={h.frontend} display={h.has_display} "
                  f"bodies={h.bodies} ai_size={h.ai_size}")
            for c in cases:
                skip = "" if viewers_possible(h, c) else "   [viewers ignored: headless]"
                print(f"    {c.name:20s} expect={{{','.join(sorted(expected_spans(h, c)))}}}{skip}")
        return 0

    # PRE-FLIGHT: does the Python mirror still match the C++ that writes the records?
    #
    # Cheap, local, and it runs before anything is launched, because THIS SCRIPT was one of the
    # five things a wire-format bump broke: it read 64-byte records with a 56-byte stride and
    # manufactured a phantom `ai` span, which read as a regression in unrelated work. A smoke test
    # that misreports because it cannot parse the file is worse than no smoke test.
    rc = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve().parent
                                             / "check_wire_agreement.py")],
                        capture_output=True, text=True)
    if rc.returncode != 0:
        print(rc.stdout + rc.stderr, end="")
        print("\nRefusing to run: this script cannot trust what it reads. Fix the mirror first.")
        return 1

    results = []
    t_start = time.time()
    for hid in host_ids:
        host = HOSTS[hid]
        for case in cases:
            label = f"host{hid}/{case.name}"
            print(f"[ RUN  ] {label:34s} ", end="", flush=True)
            t0 = time.time()
            try:
                ok, detail = run_case(host, case, args.settle, args.verbose)
            except Exception as e:                       # noqa: BLE001 - report, never abort
                ok, detail = False, f"exception: {e}"
            dt = time.time() - t0
            print(f"\r[{'  OK  ' if ok else ' FAIL '}] {label:34s} {dt:5.0f}s  {detail}")
            results.append((label, ok, detail))
    if not args.keep_running:
        for hid in host_ids:
            sh(HOSTS[hid].alias, "bash ~/determinism-lab/scripts/run_app.sh stop", timeout=120)

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed "
          f"in {time.time() - t_start:.0f}s")
    for label, _, detail in failed:
        print(f"  FAIL {label}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
