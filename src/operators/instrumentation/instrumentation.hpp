/*
 * InstrumentationOp: per-frame latency instrumentation for the Determinism
 * Lab "critical" branch.
 *
 * Timestamps (nanoseconds):
 *   t0/tm = source-specific timestamps described by the immutable sidecar: FPGA PTP for HSB,
 *           projected host-monotonic producer points for synthetic, and absent for V4L2
 *   t1 = received_s/received_ns    (repository ArrivalStampOp immediately post receiver)
 *        plus received_monotonic_ns, its paired host monotonic anchor
 *   tf/t2 = CLOCK_MONOTONIC points projected as t1_realtime + monotonic_delta. Existing wire
 *           subtraction remains valid, but wall-clock steps cannot alter host-only durations.
 *
 * Hot path (compute): reads metadata and, in the qualified default mode, performs one D2H copy
 * plus stream sync before pushing a fixed record into a lock-free SPSC ring. The diagnostic
 * no-sync mode performs neither the copy nor sync and is invalid for comparison. NO allocation,
 * NO file I/O on this path.
 * A separate writer thread (NOT on the isolated cores) drains the ring and
 * appends fixed 72-byte MetricsRecord (metrics_wire.hpp) to a per-run file on the
 * devkit. The controller dashboard PULLS that file over SSH (`tail -f`) and does all
 * aggregation/rendering — nothing but cheap appends run on the measured host.
 * (Pulling also avoids requiring devices to route back through a VPN or firewall.)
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

#include "common/metrics_wire.hpp"
#include "operators/frame_prep_timing/frame_prep_timing.hpp"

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
    // When true (default): block on cudaStreamSynchronize so t2 = "ROI result resident on host".
    // When false: enqueue no D2H copy, skip the sync, leave the result unavailable, and stamp t2
    // as a downstream dispatch observation. This A/B diagnostic invalidates the entire row.
    holoscan::Parameter<bool> result_sync_;
    holoscan::Parameter<std::shared_ptr<FramePrepTimingPool>> timing_;

    // stdout stats
    std::vector<FrameRecord> records_; // preallocated in start()
    float* pinned_roi_mean_ = nullptr;
    int64_t frame_count_ = 0;
    int64_t missing_timestamp_count_ = 0;
    int64_t invalid_metadata_count_ = 0;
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
    std::atomic<bool> write_failed_ { false };
    std::FILE* file_ = nullptr;
    bool write_enabled_ = false;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP
