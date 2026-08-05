/*
 * Determinism Lab metrics wire format — single source of truth (C++ side;
 * mirrored in metrics_wire.py). Per-frame latency records streamed over UDP
 * from each host to the Mac-side dashboard aggregator.
 *
 * One datagram = Header (16 B) + N * Record (56 B), little-endian.
 * Loss-tolerant by design (UDP); `seq` lets the aggregator detect gaps.
 */

#ifndef DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP
#define DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP

#include <cstdint>

namespace determinism_lab {

constexpr uint32_t kMetricsMagic = 0x31424C44; // 'DLB1' little-endian
// v3 adds tm_ns (the bridge's end-of-frame stamp). Bumping is what keeps a layout change from
// silently producing plausible nonsense: the aggregator refuses a run whose version it does not
// speak, and says to rebuild, rather than reading epoch timestamps as latencies.
constexpr uint8_t kMetricsVersion = 3;

// source field
//
// kSim is the synthetic front-end (no sensor at all). Appending a value does NOT change the record
// layout, so it needs no version bump -- an older aggregator reading a newer run shows "?" for the
// source rather than misreading a byte. Adding one in the MIDDLE would be a layout change in
// everything but name; append only.
enum class Source : uint8_t { kUsb = 0, kLinux = 1, kCoe = 2, kRoce = 3, kSim = 4 };
// gpu_target field
enum class GpuTarget : uint8_t { kNa = 0, kIgpu = 1, kDgpu = 2 };
// knobs bitmask
enum KnobBit : uint8_t {
    kKnobLoad = 1u << 0, // GPU-load branch active
    kKnobK1 = 1u << 1, // RT priority / core isolation
    kKnobK2 = 1u << 2, // scheduler + thread pinning
    kKnobK3 = 1u << 3, // CUDA green context
    kKnobK4 = 1u << 4, // GPU-resident graph
};

#pragma pack(push, 1)
struct MetricsHeader {
    uint32_t magic; // kMetricsMagic
    uint8_t version; // kMetricsVersion
    uint8_t host_id; // 1=t7000, 2=mini, 3=spark
    uint8_t source; // Source
    uint8_t knobs; // KnobBit bitmask
    uint32_t seq; // datagram sequence number (per publisher)
    uint16_t n_records; // number of Record that follow
    uint8_t gpu_target; // GpuTarget
    uint8_t reserved; // pad to 16 B
};
static_assert(sizeof(MetricsHeader) == 16, "MetricsHeader must be 16 bytes");

// The four spans the Determinism Lab reports, in one record:
//   t0 -> t1   photon -> memory    sensor readout + HSB transport (FPGA-owned; we cannot fix it)
//   t1 -> tf   frame preparation   CSI unpack + demosaic (ingestion compute; knobs apply)
//   tf -> t2   critical compute    the application kernel + readback (knobs apply)
//   ai_ns      AI workload         Depth Anything end-to-end, the soft-real-time branch
// Splitting prep from compute matters because "critical compute" previously included CsiToBayer,
// i.e. ingestion work, which made the headline number mean something other than what it said.
// WHICH CLOCK STAMPED WHAT — this is not bookkeeping, it decides which spans are trustworthy.
//
//   t0, tm   the FPGA's clock, on the sensor bridge
//   t1, tf, t2   the host's clock (CLOCK_REALTIME)
//
// A span between two stamps from the SAME clock is a real elapsed time. A span that crosses from
// one clock to the other is elapsed time PLUS however far the two clocks have drifted apart, and
// the clocks are aligned only once at startup. Measured on this bench: 0.36–2.6 ppm, which is
// 30–220 ms of accumulated error PER DAY. That is what made photon->memory read 330 ms with the
// bridge behaving perfectly (docs/findings/clock_drift_not_bridge_backlog.md).
//
// So of the spans below, only t1->tf, tf->t2 and tm->t0 are drift-free. t1-t0 is not.
struct MetricsRecord {
    uint64_t frame_idx; // HSB frame number (or local counter)
    int64_t t0_ns; // FPGA clock: frame start
    int64_t t1_ns; // HOST clock: receive complete (end of frame)
    int64_t tf_ns; // HOST clock: after frame preparation (unpack + demosaic); 0 = not measured
    int64_t t2_ns; // HOST clock: after critical-branch result ready
    int64_t ai_ns; // AI-branch latency for this frame, ns; 0 = AI branch not running
    uint64_t aux; // (drops << 32) | roi_result_bits
    // v3. FPGA clock: when the bridge emitted the end-of-frame metadata block. Same clock as t0,
    // so tm - t0 is a DRIFT-FREE readout time -- the only part of photon->memory that can be
    // trusted absolutely. It also makes the cross-domain hop (t1 - tm) visible on its own, and a
    // NEGATIVE value there is proof of clock skew rather than a latency. It was decoded but
    // discarded before v3, printed only to a console line, which is why an impossible negative
    // split survived a full day of measurement without anyone seeing it. 0 = not supplied.
    int64_t tm_ns;
};
static_assert(sizeof(MetricsRecord) == 64, "MetricsRecord must be 64 bytes");
#pragma pack(pop)

constexpr int kMetricsDefaultPort = 55123; // status stream on +1

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP
