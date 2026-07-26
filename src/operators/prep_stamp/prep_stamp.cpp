#include "prep_stamp.hpp"

#include <ctime>
#include <stdexcept>

namespace determinism_lab {

void PrepStampOp::setup(holoscan::OperatorSpec& spec)
{
    // Pass the frame through untouched; we only annotate metadata.
    spec.input<holoscan::gxf::Entity>("input");
    spec.output<holoscan::gxf::Entity>("output");
}

void PrepStampOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& /*context*/)
{
    auto maybe_message = op_input.receive<holoscan::gxf::Entity>("input");
    if (!maybe_message) {
        throw std::runtime_error("PrepStampOp: no input message received");
    }

    // Same CLOCK_REALTIME domain as t1 (ArrivalStampOp / RoceReceiverOp) and t2
    // (InstrumentationOp), so both spans are single-clock differences.
    //
    // NOTE this is a HOST timestamp taken when the entity reaches this operator. The demosaic
    // kernel upstream is asynchronous, so tf marks "prep work has been ENQUEUED and the frame
    // handed on", not "prep has finished on the GPU". That is consistent with how t2 is taken
    // (InstrumentationOp does an explicit stream sync before stamping), so tf->t2 still bounds
    // the critical kernel; the caveat is that a slow demosaic shows up in tf->t2 rather than
    // t1->tf. Making prep exact would need a stream sync here, which would itself perturb the
    // pipeline -- deliberately not done.
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);

    auto meta = metadata();
    if (meta) {
        meta->set("prepared_s", static_cast<int64_t>(now.tv_sec));
        meta->set("prepared_ns", static_cast<int64_t>(now.tv_nsec));
    }

    op_output.emit(maybe_message.value(), "output");
}

} // namespace determinism_lab
