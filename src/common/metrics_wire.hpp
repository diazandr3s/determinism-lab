/*
 * Determinism Lab metrics wire format — single source of truth (C++ side;
 * mirrored in metrics_wire.py). Per-frame latency records streamed over UDP
 * from each host to the Mac-side dashboard aggregator.
 *
 * One datagram = Header (16 B) + N * Record (40 B), little-endian.
 * Loss-tolerant by design (UDP); `seq` lets the aggregator detect gaps.
 */

#ifndef DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP
#define DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP

#include <cstdint>

namespace determinism_lab {

constexpr uint32_t kMetricsMagic = 0x31424C44; // 'DLB1' little-endian
constexpr uint8_t kMetricsVersion = 1;

// source field
enum class Source : uint8_t { kUsb = 0, kLinux = 1, kCoe = 2, kRoce = 3 };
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

struct MetricsRecord {
    uint64_t frame_idx; // HSB frame number (or local counter)
    int64_t t0_ns; // PTP at FPGA (frame start) — NOTE: absolute is bench-unreliable
    int64_t t1_ns; // host receive (end of frame)
    int64_t t2_ns; // host, after critical-branch result ready
    uint64_t aux; // (drops << 32) | roi_result_bits
};
static_assert(sizeof(MetricsRecord) == 40, "MetricsRecord must be 40 bytes");
#pragma pack(pop)

constexpr int kMetricsDefaultPort = 55123; // status stream on +1

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_METRICS_WIRE_HPP
