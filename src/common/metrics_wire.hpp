/*
 * Determinism Lab metrics record-file ABI — single source of truth (C++ side;
 * mirrored in metrics_wire.py). Apps append fixed 72-byte records to per-run files; the
 * controller retrieves them over SSH. The JSON sidecar carries version, source, device, and
 * provenance, so no network/datagram header is part of the runtime format.
 */

#ifndef DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP
#define DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP

#include <cstdint>

namespace determinism_lab {

// v4 adds frame_prep_gpu_ns, measured with non-blocking CUDA events. Bumping is what keeps a layout change from
// silently producing plausible nonsense: the aggregator refuses a run whose version it does not
// speak, and says to rebuild, rather than reading epoch timestamps as latencies.
constexpr uint8_t kMetricsVersion = 4;

// Sidecar source code
//
// kSim is the synthetic front-end (no sensor at all). Appending a value does NOT change the record
// layout, so it needs no version bump -- an older aggregator reading a newer run shows "?" for the
// source rather than misreading a byte. Adding one in the MIDDLE would be a layout change in
// everything but name; append only.
enum class Source : uint8_t { kUsb = 0, kLinux = 1, kCoe = 2, kRoce = 3, kSim = 4 };
// Sidecar gpu_target code
enum class GpuTarget : uint8_t { kNa = 0, kIgpu = 1, kDgpu = 2 };
// knobs bitmask
enum KnobBit : uint8_t {
    kKnobLoad = 1u << 0, // GPU-load branch active
    kKnobK1 = 1u << 1, // RT scheduling priority (K2 owns CPU affinity)
    kKnobK2 = 1u << 2, // scheduler + thread pinning
    kKnobK3 = 1u << 3, // CUDA green context
    kKnobK4 = 1u << 4, // GPU-resident graph
};

#pragma pack(push, 1)
// The timestamp/duration evidence the Determinism Lab derives from this wire layout:
//   t0 -> t1   source timestamp -> post-receiver observation (experimental across HSB clocks)
//   t1 -> t2   critical host path  receiver observation -> synchronized result (comparison-grade)
//   t1 -> tf   host dispatch through asynchronous frame-preparation enqueue (experimental)
//   tf -> t2   async preparation completion + critical kernel/readback (experimental)
//   ai_ns      topology-local accepted AI work -> synchronized result; topology/drop-qualified
// tf is not a CUDA completion event. The two component spans are diagnostic and cannot be treated
// as a completed-preparation/kernel-only decomposition; their sum t2-t1 is the stable host path.
// WHICH CLOCK STAMPED WHAT — this is not bookkeeping, it decides which spans are trustworthy.
//
//   HSB t0,tm   the FPGA's PTP clock
//   synthetic t0,tm   CLOCK_MONOTONIC source points projected onto t1's realtime anchor
//   t1   CLOCK_REALTIME sampled by repository ArrivalStampOp immediately post receiver, paired
//        with a private CLOCK_MONOTONIC metadata anchor
//   tf,t2   host CLOCK_MONOTONIC points encoded as t1 + monotonic delta
//
// The sidecar's `determinism-lab/timestamps/v1` envelope is authoritative for each source. A span
// between two stamps from the SAME clock is a real elapsed time. A span that crosses from
// one clock to the other also contains their offset and any rate error. PTP may discipline the
// clocks continuously; the run sidecar records only bounded lock/offset evidence and that evidence
// does not establish the exact receiver event semantics. The active metric contract is in
// AGENTS.md documents the measurement data flow.
//
// t1, tf and t2 share an anchored host clock, while t0->tm is same-FPGA-clock. That makes t1->t2
// and t0->tm elapsed durations; same-clock arithmetic alone does not make the tf split semantically
// decomposable. t1-t0 crosses source/host clocks and is not promoted by PTP evidence alone.
struct MetricsRecord {
    uint64_t frame_idx; // HSB frame number (or local counter)
    int64_t t0_ns; // source timestamp per sidecar; HSB FPGA, synthetic host projection, or absent
    int64_t t1_ns; // HOST clock: repository post-receiver observation boundary
    int64_t tf_ns; // HOST clock: after async frame-preparation enqueue; 0 = not measured
    int64_t t2_ns; // HOST point; synchronized result only when sidecar result_sync is true
    int64_t ai_ns; // accepted-work AI duration in AI-only stream; always 0 in critical records
    uint64_t aux; // (drops << 32) | roi_result_bits
    // v3 source payload timestamp per sidecar. On HSB it is the FPGA end-of-frame metadata stamp
    // and tm-t0 is same-FPGA-clock Sensor Readout. Synthetic uses a projected host producer point;
    // V4L2 supplies 0. Cross-domain t1-tm is clock/event evidence, not latency or an ordering rule.
    int64_t tm_ns;
    // CUDA-event elapsed time from the post-receiver stream boundary through the final frame
    // preparation dependency. Zero means the event pair was unavailable/correlation failed and
    // invalidates this metric for the run; it does not invalidate the complete t1->t2 host path.
    int64_t frame_prep_gpu_ns;
};
static_assert(sizeof(MetricsRecord) == 72, "MetricsRecord must be 72 bytes");
#pragma pack(pop)

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP
