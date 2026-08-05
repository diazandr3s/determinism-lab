"""Determinism Lab metrics wire format — Python mirror of src/common/metrics_wire.hpp.

One UDP datagram = Header (16 B) + N * Record (40 B), little-endian.
"""

import struct

MAGIC = 0x31424C44  # 'DLB1'
VERSION = 3
DEFAULT_PORT = 55123

# <  little-endian
# I  magic (u32)   B ver  B host_id  B source  B knobs
# I  seq (u32)     H n_records       B gpu_target  B reserved
_HEADER = struct.Struct("<IBBBBIHBB")
# v3: frame_idx u64, t0 t1 tf t2 ai i64, aux u64, tm i64
#
# WHICH CLOCK: t0 and tm are the FPGA's, t1/tf/t2 are the host's. A span within one clock is a real
# elapsed time; a span across the two also carries however far the clocks have drifted apart, which
# on this bench is 0.36-2.6 ppm = 30-220 ms PER DAY. So tm-t0 (readout) is trustworthy and t1-t0
# (photon->memory) is not. See docs/findings/clock_drift_not_bridge_backlog.md.
_RECORD = struct.Struct("<Qqqqqq Qq")
HEADER_SIZE = _HEADER.size  # 16
RECORD_SIZE = _RECORD.size  # 64 in v3 (was 56 in v2, before tm was added)

# Re-exported so the scripts in scripts/ can read run files without each declaring its own
# struct.Struct. Every time one of them did, it eventually went stale: the v2 -> v3 bump broke
# smoke_test.py, clock_ratio.py and transport_soak.py, each silently, each producing confident
# wrong numbers from a 56-byte stride over 64-byte records. There is exactly one layout; there
# should be exactly one place that spells it.
RECORD = _RECORD

# Mirrors `enum class Source` in src/common/metrics_wire.hpp, and scripts/check_wire_agreement.py
# asserts that it still does. "sim" is the synthetic front-end -- no sensor at all.
SOURCE_NAMES = {0: "usb", 1: "linux", 2: "coe", 3: "roce", 4: "sim"}
GPU_NAMES = {0: "-", 1: "igpu", 2: "dgpu"}
KNOB_BITS = {"load": 1 << 0, "k1": 1 << 1, "k2": 1 << 2, "k3": 1 << 3, "k4": 1 << 4}


def parse_datagram(data: bytes):
    """Yield (header_dict, [record_dicts]) or raise ValueError on a bad datagram."""
    if len(data) < HEADER_SIZE:
        raise ValueError("short datagram")
    magic, ver, host, src, knobs, seq, n, gpu, _rsvd = _HEADER.unpack_from(data, 0)
    if magic != MAGIC:
        raise ValueError(f"bad magic {magic:#x}")
    header = {
        "host_id": host,
        "source": src,
        "source_name": SOURCE_NAMES.get(src, "?"),
        "knobs": knobs,
        "knob_names": [k for k, b in KNOB_BITS.items() if knobs & b],
        "seq": seq,
        "gpu_target": gpu,
        "gpu_name": GPU_NAMES.get(gpu, "?"),
        "n": n,
    }
    records = []
    off = HEADER_SIZE
    for _ in range(n):
        if off + RECORD_SIZE > len(data):
            break
        frame, t0, t1, tf, t2, ai, aux = _RECORD.unpack_from(data, off)
        off += RECORD_SIZE
        # tf == 0 means the app did not measure frame preparation (older build, or a pipeline
        # with no prep stage). Fall back to attributing the whole span to compute rather than
        # inventing a split, so an unmeasured field never silently becomes a plausible number.
        have_tf = tf > 0 and t1 > 0
        records.append(
            {
                "frame": frame,
                "t0_ns": t0,
                "t1_ns": t1,
                "tf_ns": tf,
                "t2_ns": t2,
                # host-clock spans (trustworthy); transport/e2e also need FPGA PTP
                "prep_us": (tf - t1) / 1e3 if have_tf else None,
                "compute_us": (t2 - tf) / 1e3 if have_tf else (t2 - t1) / 1e3,
                "transport_us": (t1 - t0) / 1e3,
                "e2e_us": (t2 - t0) / 1e3,
                "ai_us": ai / 1e3 if ai > 0 else None,
                "drops": aux >> 32,
            }
        )
    return header, records
