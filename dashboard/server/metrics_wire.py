"""Determinism Lab metrics wire format — Python mirror of src/common/metrics_wire.hpp.

One UDP datagram = Header (16 B) + N * Record (40 B), little-endian.
"""

import struct

MAGIC = 0x31424C44  # 'DLB1'
VERSION = 1
DEFAULT_PORT = 55123

# <  little-endian
# I  magic (u32)   B ver  B host_id  B source  B knobs
# I  seq (u32)     H n_records       B gpu_target  B reserved
_HEADER = struct.Struct("<IBBBBIHBB")
_RECORD = struct.Struct("<Qqqq Q")  # frame_idx u64, t0 t1 t2 i64, aux u64
HEADER_SIZE = _HEADER.size  # 16
RECORD_SIZE = _RECORD.size  # 40

SOURCE_NAMES = {0: "usb", 1: "linux", 2: "coe", 3: "roce"}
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
        frame, t0, t1, t2, aux = _RECORD.unpack_from(data, off)
        off += RECORD_SIZE
        records.append(
            {
                "frame": frame,
                "t0_ns": t0,
                "t1_ns": t1,
                "t2_ns": t2,
                # compute-path (host-clock, trustworthy); transport/e2e need PTP (bench-broken)
                "compute_us": (t2 - t1) / 1e3,
                "transport_us": (t1 - t0) / 1e3,
                "e2e_us": (t2 - t0) / 1e3,
                "drops": aux >> 32,
            }
        )
    return header, records
