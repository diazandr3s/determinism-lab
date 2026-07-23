/*
 * InstrumentationOp: per-frame latency instrumentation for the Determinism
 * Lab "critical" branch.
 *
 * Timestamps (all CLOCK_REALTIME / PTP domain, nanoseconds):
 *   t0 = timestamp_s/timestamp_ns  (PTP time at the FPGA when the first
 *        sensor data of the frame arrived; from app metadata, set by
 *        RoceReceiverOp)
 *   t1 = received_s/received_ns    (host time when the receiver thread saw
 *        the end-of-frame event; from app metadata)
 *   t2 = clock_gettime(CLOCK_REALTIME) taken here, after the ROI result is
 *        available on the host.
 *
 * Prints one per-frame line every `print_every` frames and a stats summary
 * (min/mean/p50/p99/max in microseconds) on shutdown. Per-frame records go
 * into a preallocated vector: no per-frame allocation.
 */

#ifndef DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP
#define DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP

#include <cstdint>
#include <vector>

#include <holoscan/holoscan.hpp>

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
        int64_t t0_ns; // PTP at FPGA, first data of frame
        int64_t t1_ns; // host receive (end of frame seen)
        int64_t t2_ns; // host, ROI result available
        float roi_mean;
    };

    void print_summary() const;

    holoscan::Parameter<int64_t> record_capacity_;
    holoscan::Parameter<int64_t> print_every_;

    std::vector<FrameRecord> records_; // preallocated in start()
    float* pinned_roi_mean_ = nullptr; // pinned host destination for D2H copy
    int64_t frame_count_ = 0;
    int64_t missing_timestamp_count_ = 0;
    bool summary_printed_ = false;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_INSTRUMENTATION_HPP
