#include "arrival_stamp.hpp"

#include <ctime>
#include <stdexcept>

namespace determinism_lab {

void ArrivalStampOp::setup(holoscan::OperatorSpec& spec)
{
    // Pass the frame through untouched; we only annotate metadata.
    spec.input<holoscan::gxf::Entity>("input");
    spec.output<holoscan::gxf::Entity>("output");
}

void ArrivalStampOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& /*context*/)
{
    auto maybe_message = op_input.receive<holoscan::gxf::Entity>("input");
    if (!maybe_message) {
        throw std::runtime_error("ArrivalStampOp: no input message received");
    }

    // t1 = host receive time, in the same CLOCK_REALTIME domain the Benchmark op
    // uses for t2, so t2 - t1 is a clean single-clock compute-path latency.
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    const int64_t received_s = static_cast<int64_t>(now.tv_sec);
    const int64_t received_ns = static_cast<int64_t>(now.tv_nsec);

    // Publish t1 (and a frame index) into the metadata dictionary, mirroring the
    // keys RoceReceiverOp uses on the HSB path so InstrumentationOp reads them
    // uniformly. t0 (sensor PTP) has no meaning for a USB webcam, so it is left 0.
    auto meta = metadata();
    if (meta) {
        meta->set("received_s", received_s);
        meta->set("received_ns", received_ns);
        meta->set("frame_number", frame_count_);
    }
    frame_count_++;

    op_output.emit(maybe_message.value(), "output");
}

} // namespace determinism_lab
