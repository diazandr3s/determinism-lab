/*
 * PrepStampOp -- stamps tf's CLOCK_MONOTONIC source point after frame-preparation work has been
 * enqueued. InstrumentationOp later encodes it relative to t1's realtime anchor for wire
 * compatibility; duration arithmetic never uses CLOCK_REALTIME.
 *
 * The preceding demosaic may execute asynchronously on CUDA. Therefore tf is an enqueue/handoff
 * boundary, not proof that frame preparation has completed, and the two diagnostic components do
 * not form an independently comparable preparation/kernel decomposition:
 *
 *   t1 -> tf   receiver observation through asynchronous preparation enqueue
 *   tf -> t2   asynchronous preparation completion plus critical kernel and readback
 *
 * The comparison-grade host latency is the complete t1 -> t2 path. CUDA-event evidence would be
 * required before either component could be called completed preparation or kernel-only time.
 */

#ifndef DETERMINISM_LAB_OPERATORS_PREP_STAMP_HPP
#define DETERMINISM_LAB_OPERATORS_PREP_STAMP_HPP

#include <cstdint>

#include <holoscan/holoscan.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>

#include "operators/frame_prep_timing/frame_prep_timing.hpp"

namespace determinism_lab {

class PrepStampOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(PrepStampOp)

    PrepStampOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    holoscan::Parameter<std::shared_ptr<FramePrepTimingPool>> timing_;
    holoscan::Parameter<std::shared_ptr<holoscan::CudaStreamPool>> cuda_stream_pool_;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_PREP_STAMP_HPP
