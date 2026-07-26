/*
 * InstrumentationOp: per-frame latency instrumentation for the Determinism
 * Lab "critical" branch.
 *
 * Timestamps (nanoseconds):
 *   t0 = timestamp_s/timestamp_ns  (PTP time at the FPGA, frame start; from app
 *        metadata set by RoceReceiverOp). NOTE: absolute FPGA-vs-host offset is
 *        bench-unreliable (bitstream skew) — the demo uses compute-path jitter.
 *   t1 = received_s/received_ns    (host receive of end-of-frame; app metadata)
 *   t2 = clock_gettime(CLOCK_REALTIME) here, after the ROI result is on the host.
 *
 * Hot path (compute): reads metadata, one D2H copy + stream sync, pushes a fixed
 * record into a lock-free SPSC ring. NO allocation, NO file I/O on this path.
 * A separate writer thread (NOT on the isolated cores) drains the ring and
 * appends fixed 40-byte MetricsRecord (metrics_wire.hpp) to a per-run file on the
 * devkit. The Mac-side dashboard PULLS that file over SSH (`tail -f`) and does all
 * aggregation/rendering — nothing but cheap appends run on the measured host.
 * (Push-to-Mac isn't possible: devkits can't route back over the VPN.)
 *
 * Also keeps the stdout per-frame line + shutdown stats summary for headless use.
 */

#ifndef DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP
#define DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP

#include <atomic>
#include <cstdint>
#include <string>
#include <thread>
#include <vector>

#include <holoscan/holoscan.hpp>

#include "operators/ai_benchmark/ai_benchmark.hpp"

#include "common/metrics_wire.hpp"

namespace determinism_lab {

class InstrumentationOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(InstrumentationOp)

    InstrumentationOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void start() override;
    void stop() override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    struct FrameRecord {
        int64_t frame_number;
        int64_t t0_ns;
        int64_t t1_ns;
        int64_t t2_ns;
        float roi_mean;
    };

    void print_summary() const;
    void writer_loop(); // drains the ring, appends records to the run file; own thread

    // config
    holoscan::Parameter<int64_t> record_capacity_;
    holoscan::Parameter<int64_t> print_every_;
    holoscan::Parameter<std::string> metrics_file_;
    // Optional: shared channel carrying the AI branch's latest latency. Read directly rather
    // than via metadata, because the AI branch runs with metadata disabled by design.
    holoscan::Parameter<std::shared_ptr<AiLatencyChannel>> ai_channel_; // per-run .bin path (empty => no stream)
    // When true (default): block on cudaStreamSynchronize so t2 = "ROI result resident on host".
    // When false: skip the sync and stamp t2 right after launching the D2H copy = "critical op
    // finished dispatching" (tighter, but the GPU result isn't guaranteed landed). A/B knob for
    // the 0.7ms-baseline regression hunt.
    holoscan::Parameter<bool> result_sync_;

    // stdout stats
    std::vector<FrameRecord> records_; // preallocated in start()
    float* pinned_roi_mean_ = nullptr;
    int64_t frame_count_ = 0;
    int64_t missing_timestamp_count_ = 0;
    bool summary_printed_ = false;

    // lock-free SPSC ring (producer = compute thread, consumer = publisher thread)
    static constexpr size_t kRingSize = 8192; // power of 2
    std::vector<MetricsRecord> ring_; // sized kRingSize in start()
    std::atomic<uint64_t> ring_head_ { 0 }; // producer index (monotonic)
    std::atomic<uint64_t> ring_tail_ { 0 }; // consumer index (monotonic)
    std::atomic<uint32_t> drops_ { 0 }; // ring-full drops

    // writer
    std::thread writer_;
    std::atomic<bool> running_ { false };
    std::FILE* file_ = nullptr;
    bool write_enabled_ = false;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP
