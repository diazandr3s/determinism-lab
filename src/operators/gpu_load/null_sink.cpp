#include "null_sink.hpp"

namespace determinism_lab {

void NullSinkOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::gxf::Entity>("input");
}

void NullSinkOp::compute(holoscan::InputContext& op_input,
    holoscan::OutputContext& /*op_output*/, holoscan::ExecutionContext& /*context*/)
{
    // Receive and discard: the GPU-load branch exists only for GPU contention.
    op_input.receive<holoscan::gxf::Entity>("input");
    count_++;
}

} // namespace determinism_lab
