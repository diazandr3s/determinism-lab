/*
 * ArrivalStampOp: stamps the host receive time (t1) into the frame metadata as
 * soon as a frame enters the pipeline, then passes the frame through unchanged.
 *
 * This is the V4L2/USB analogue of the HSB path's RoceReceiverOp, which records
 * a "received" timestamp in metadata. A stock Holoscan V4L2VideoCaptureOp does
 * not stamp a receive time, so this tiny pass-through op provides t1 for the
 * Benchmark (InstrumentationOp) to compute the compute-path latency t2 - t1.
 *
 * Part of the Determinism Lab "critical" branch (Act 1 demo).
 */

#ifndef DETERMINISM_LAB_OPERATORS_ARRIVAL_STAMP_HPP
#define DETERMINISM_LAB_OPERATORS_ARRIVAL_STAMP_HPP

#include <cstdint>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

class ArrivalStampOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(ArrivalStampOp)

    ArrivalStampOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    int64_t frame_count_ = 0;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_ARRIVAL_STAMP_HPP
