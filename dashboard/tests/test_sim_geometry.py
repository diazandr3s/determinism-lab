"""Pin the synthetic-frame geometry rule, which exists in TWO languages.

`--sim-bytes` names a payload size; the width is held and the height derived, rounded UP to a
whole row so the frame stays a real image. That rule is implemented in:

    src/capture/synthetic_source.cpp        resolve_sim_geometry()   -- what actually runs
    dashboard/server/platform_profile.py    sim_geometry()           -- what the UI labels with
    src/apps/critical_path_distributed      calls the C++ one, for the UCXX receive buffer

Three readers, one rule. This project has been bitten five separate times by a duplicated wire
definition drifting (see scripts/check_wire_agreement.py), and the failure mode here is the same
shape: nothing raises, the label just stops matching the payload and a transport study ends up
with a wrong x-axis. The table below is the rule. Changing either implementation should mean
changing this table on purpose, not discovering the difference in a chart.

The C++ cannot be executed from here -- it needs CUDA and Holoscan -- so this checks the Python
against the SPEC, and the C++ is held to the same table by review. Both are ceil-divides over
`width * 4`; if you change one, the arithmetic here is what says what the other must do.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp

# (sim_width, sim_height, sim_bytes) -> (width, height, achieved_bytes)
CASES = [
    # bytes unset: the geometry is taken literally
    ((1920, 1080, 0), (1920, 1080, 1920 * 1080 * 4)),
    ((640, 480, 0), (640, 480, 640 * 480 * 4)),
    # bytes set: width held, height derived, rounded UP to a whole row
    ((1920, 1080, 8 * 1024 * 1024), (1920, 1093, 1920 * 1093 * 4)),   # 8 MiB -> 1092.27 rows
    ((1920, 1080, 1920 * 500 * 4), (1920, 500, 1920 * 500 * 4)),      # exact multiple: no rounding
    ((1920, 1080, 1), (1920, 1, 1920 * 4)),                           # tiny: one row, not zero
    ((640, 480, 16 * 1024 * 1024), (640, 6554, 640 * 6554 * 4)),      # narrow frame, many rows
    # a 4K-Bayer-sized payload, for comparing against the real sensor bridge's 16.6 MB
    ((3840, 2160, 3840 * 2160 * 2), (3840, 1080, 3840 * 1080 * 4)),
]


def geometry(width, height, sim_bytes):
    e = pp.HostEntry(9, "sim", "localhost", "unknown", "sim",
                     sim_width=width, sim_height=height, sim_bytes=sim_bytes)
    return pp._resolve(e).sim_geometry()


bad = 0
for args, want in CASES:
    got = geometry(*args)
    if got != want:
        print(f"  MISMATCH  sim_width={args[0]} sim_height={args[1]} sim_bytes={args[2]}: "
              f"got {got}, expected {want}")
        bad = 1
if not bad:
    print(f"ok  sim geometry rule holds for {len(CASES)} cases")

# The achieved size must never be SMALLER than the request. Under-sizing is the dangerous
# direction: the UCXX receive buffer is sized from this, and a buffer smaller than the payload
# fails every receive with "Message truncated" -- silently, until the first frame.
for req in (1, 1000, 8 * 1024 * 1024, 1920 * 4, 1920 * 4 + 1, 100_000_003):
    _, _, got_bytes = geometry(1920, 1080, req)
    if got_bytes < req:
        print(f"  MISMATCH  {req} B requested, {got_bytes} B achieved -- under-sized")
        bad = 1
    if got_bytes - req >= 1920 * 4:
        print(f"  MISMATCH  {req} B requested, {got_bytes} B achieved -- over a full row of slack")
        bad = 1
if not bad:
    print("ok  achieved size is never under the request, and never over by a full row")

# The UI dict carries the ACHIEVED geometry, not the requested one. The flow diagram labels the
# generator node with it, and a label that disagrees with the payload is the whole problem.
d = pp._resolve(pp.HostEntry(9, "sim", "localhost", "unknown", "sim",
                             sim_bytes=8 * 1024 * 1024)).ui_dict()
if d["sim"]["bytes"] != 1920 * 1093 * 4 or d["sim"]["height"] != 1093:
    print(f"  MISMATCH  ui_dict reports {d['sim']}, not the achieved geometry")
    bad = 1
if not bad:
    print("ok  ui_dict reports the achieved geometry")

print("\nall sim geometry checks passed" if not bad else "\nsim geometry checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("sim-geometry checks failed")
