"""Canonical Python implementation of the Determinism Lab fixed-record file ABI.

Apps append raw 72-byte little-endian records to per-run files and the controller retrieves those
files over SSH. Version, source, device identity, and provenance live in the adjacent JSON sidecar.
Readers validate exact file alignment and every record before interpreting any latency value.
"""

import struct

VERSION = 4

# v4: frame_idx u64, t0 t1 tf t2 ai i64, aux u64, tm i64, frame_prep_gpu_ns i64
#
# Clock and event semantics are declared by the run's timestamp-contract sidecar. HSB t0/tm use
# FPGA PTP while t1/tf/t2 encode host observations/durations; synthetic t0/tm are projected onto
# the host realtime anchor; V4L2 omits them. The wire parser preserves incoherent split records so
# metric-level qualification can mark them invalid with an exact diagnostic instead of silently
# dropping them or presenting them as latency.
RECORD_V3 = struct.Struct("<Qqqqqq Qq")
RECORD = struct.Struct("<Qqqqqq Qqq")
RECORD_SIZE = RECORD.size  # 72 in v4

# Re-exported so the scripts in scripts/ can read run files without each declaring its own
# struct.Struct. Every time one of them did, it eventually went stale: the v2 -> v3 bump broke
# smoke_test.py, clock_ratio.py and transport_soak.py, each silently, each producing confident
# wrong numbers from a 56-byte stride over 64-byte records. There is exactly one layout; there
# should be exactly one place that spells it.
def record_struct(version):
    """Return the exact historical codec for a declared sidecar wire version."""
    if version == 3:
        return RECORD_V3
    if version == VERSION:
        return RECORD
    raise ValueError(f"unsupported metrics wire version {version}")

# Mirrors `enum class Source` in src/common/metrics_wire.hpp, and scripts/check_wire_agreement.py
# asserts that it still does. "sim" is the synthetic front-end -- no sensor at all.
SOURCE_NAMES = {0: "usb", 1: "linux", 2: "coe", 3: "roce", 4: "sim"}
GPU_NAMES = {0: "-", 1: "igpu", 2: "dgpu"}
KNOB_BITS = {"load": 1 << 0, "k1": 1 << 1, "k2": 1 << 2, "k3": 1 << 3, "k4": 1 << 4}


def validate_record_tuple(record, allow_ai_only=False):
    """Validate and return one unpacked v3/v4 record tuple.

    Source/host spans are deliberately not required to be positive. The parser enforces host-side
    encoding and structural presence only; source split ordering is a metric-level diagnostic so
    a bad record cannot disappear from the benchmark evidence. Missing timestamps use zero.
    """
    if not isinstance(record, (tuple, list)) or len(record) not in (8, 9):
        raise ValueError("metrics record must contain exactly 8 (v3) or 9 (v4) fields")
    frame, t0, t1, tf, t2, ai, _aux, tm = record[:8]
    frame_prep_gpu = record[8] if len(record) == 9 else 0
    if frame == (1 << 64) - 1:
        raise ValueError("invalid frame index sentinel")
    if any(v < 0 for v in (t0, t1, tf, t2, ai, tm, frame_prep_gpu)):
        raise ValueError("negative timestamp or duration")
    ai_only = allow_ai_only and ai > 0 and not any((t0, t1, tf, t2, tm))
    if ai_only:
        return tuple(record)
    if t1 <= 0 or t2 <= 0:
        raise ValueError("missing required host timestamps")
    if tf:
        if tf < t1 or t2 < tf:
            raise ValueError("host timestamps are out of order")
    elif t2 < t1:
        raise ValueError("host timestamps are out of order")
    if tm and not t0:
        raise ValueError("FPGA readout timestamp without frame timestamp")
    return tuple(record)


def validate_ai_record_tuple(record):
    """Validate one record from the independent AI-role stream.

    ``allow_ai_only=True`` on the generic decoder means "AI-only records are also legal"; it does
    not mean that a critical-path record is forbidden.  Role files need the stronger contract:
    every duration is an accepted AI sample, every host/source stamp is absent, and ``aux`` is the
    native cumulative admission-drop counter.
    """
    validated = validate_record_tuple(record, allow_ai_only=True)
    _frame, t0, t1, tf, t2, ai, _aux, tm = validated[:8]
    frame_prep_gpu = validated[8] if len(validated) == 9 else 0
    if ai <= 0 or any((t0, t1, tf, t2, tm, frame_prep_gpu)):
        raise ValueError("AI role record must contain only frame_idx, ai_ns, and cumulative drops")
    return validated


def validate_critical_record_tuple(record):
    """Validate one record from the critical-role stream.

    Current applications publish AI durations only through the independently keyed AI role file.
    Accepting an inline duration here would mix two admission windows and double-source one metric.
    """
    validated = validate_record_tuple(record)
    if validated[5] != 0:
        raise ValueError("critical role record must not contain an inline AI duration")
    return validated


def validate_ai_record_sequence(records):
    """Validate the cross-record invariants of an AI-role evidence sequence.

    Accepted AI sample indices are contiguous by native contract.  ``aux`` is a monotonically
    increasing cumulative count, not the packed critical-stream auxiliary field.  A regression in
    either value means records from different runs were mixed or the evidence is corrupt, so the
    controller must fail closed rather than report a plausible latency distribution.
    """
    output = []
    previous_frame = previous_drops = None
    for index, record in enumerate(records):
        validated = validate_ai_record_tuple(record)
        frame = int(validated[0])
        drops = int(validated[6])
        if previous_frame is not None and frame != previous_frame + 1:
            raise ValueError(
                f"AI sample indices are not contiguous at record {index}: "
                f"{previous_frame} -> {frame}"
            )
        if previous_drops is not None and drops < previous_drops:
            raise ValueError(
                f"AI cumulative admission drops regressed at record {index}: "
                f"{previous_drops} -> {drops}"
            )
        output.append(validated)
        previous_frame, previous_drops = frame, drops
    return output


def validate_critical_record_sequence(records):
    """Validate critical records and require strictly increasing frame identities.

    Gaps remain valid dropped-frame evidence. Duplicate or regressing identities cannot describe
    one append-only run and therefore fail closed.
    """
    output = []
    previous_frame = None
    for index, record in enumerate(records):
        validated = validate_critical_record_tuple(record)
        frame = int(validated[0])
        if previous_frame is not None and frame <= previous_frame:
            raise ValueError(
                f"critical frame indices are not strictly increasing at record {index}: "
                f"{previous_frame} -> {frame}"
            )
        output.append(validated)
        previous_frame = frame
    return output


def record_dict(record):
    """Convert one record without assigning source-specific semantics absent its sidecar."""
    validated = validate_record_tuple(record)
    frame, t0, t1, tf, t2, ai, aux, tm = validated[:8]
    frame_prep_gpu = validated[8] if len(validated) == 9 else 0
    have_tf = tf > 0
    return {
        "frame": frame,
        "t0_ns": t0,
        "t1_ns": t1,
        "tf_ns": tf,
        "t2_ns": t2,
        "tm_ns": tm,
        "receiver_to_prep_enqueue_us": (tf - t1) / 1e3 if have_tf else None,
        "prep_enqueue_to_result_us": (t2 - tf) / 1e3 if have_tf else None,
        "host_path_us": (t2 - t1) / 1e3,
        "frame_prep_gpu_us": frame_prep_gpu / 1e3 if frame_prep_gpu > 0 else None,
        # Interpretation comes from the source-specific timestamp contract. In particular, HSB
        # t1-t0 remains experimental even with PTP evidence; synthetic uses a common anchor.
        "source_to_memory_observation_us": (t1 - t0) / 1e3 if t0 else None,
        "ai_us": ai / 1e3 if ai > 0 else None,
        "drops": aux >> 32,
    }
