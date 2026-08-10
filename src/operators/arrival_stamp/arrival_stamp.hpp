/*
 * ArrivalStampOp: stamps the application-observed post-receiver boundary (t1) into frame metadata
 * and passes the frame through unchanged.
 *
 * It is deliberately used after every receiver, including HSB. Vendor `received_*` semantics are
 * not part of this benchmark contract; this op overwrites those keys with a timestamp whose
 * location is visible in our graph. It also records the paired CLOCK_MONOTONIC anchor used for
 * every host-only duration.
 *
 * Part of the Determinism Lab "critical" branch (Act 1 demo).
 */

#ifndef DETERMINISM_LAB_OPERATORS_ARRIVAL_STAMP_HPP
#define DETERMINISM_LAB_OPERATORS_ARRIVAL_STAMP_HPP

#include <cstdint>

#include <holoscan/holoscan.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>

#include "operators/frame_prep_timing/frame_prep_timing.hpp"

namespace determinism_lab {

class ArrivalStampOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(ArrivalStampOp)

    ArrivalStampOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    holoscan::Parameter<std::shared_ptr<FramePrepTimingPool>> timing_;
    holoscan::Parameter<std::shared_ptr<holoscan::CudaStreamPool>> cuda_stream_pool_;
    // Used only when the source did not provide a stable frame number (for example V4L2).
    int64_t frame_count_ = 0;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_ARRIVAL_STAMP_HPP
