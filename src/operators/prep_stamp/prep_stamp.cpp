#include "prep_stamp.hpp"

#include <stdexcept>

#include "common/timestamp_contract.hpp"
#include "operators/branch_flow/branch_flow.hpp"

namespace determinism_lab {

void PrepStampOp::setup(holoscan::OperatorSpec& spec)
{
    // Pass the frame through untouched; we only annotate metadata.
    branch_flow_input(spec, "input", "CRITICAL");
    spec.output<holoscan::gxf::Entity>("output");
    spec.param(timing_, "timing", "Frame preparation timing",
        "Shared CUDA-event timing pool");
    spec.param(cuda_stream_pool_, "cuda_stream_pool", "CudaStreamPool",
        "Optional CUDA stream pool used when the input does not already carry a stream",
        std::shared_ptr<holoscan::CudaStreamPool>(nullptr));
}

void PrepStampOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& /*context*/)
{
    auto maybe_message = op_input.receive<holoscan::gxf::Entity>("input");
    if (!maybe_message) {
        throw std::runtime_error("PrepStampOp: no input message received");
    }

    // Host duration stamps are CLOCK_MONOTONIC. InstrumentationOp projects this point onto t1's
    // realtime anchor only when serializing tf, so an NTP/PTP wall-clock step cannot change either
    // host-only span.
    //
    // NOTE this is a HOST timestamp taken when the entity reaches this operator. The demosaic
    // kernel upstream is asynchronous, so tf marks "prep work has been ENQUEUED and the frame
    // handed on", not "prep has finished on the GPU". That is consistent with how t2 is taken
    // (InstrumentationOp does an explicit stream sync before stamping), so a slow demosaic can
    // appear in tf->t2. Neither component is completed-preparation or kernel-only evidence.
    // Making the split exact would need CUDA events (or a perturbing sync) here; deliberately not
    // done. The full t1->t2 host path remains the comparison/deadline measurement.
    auto meta = metadata();
    if (!meta) {
        throw std::runtime_error("PrepStampOp: metadata dictionary is unavailable");
    }
    const int64_t arrival_ns = meta->get<int64_t>(kArrivalMonotonicMetadata, 0);
    const int64_t prepared_ns = read_clock_ns(CLOCK_MONOTONIC, "PrepStampOp");
    if (arrival_ns <= 0 || prepared_ns < arrival_ns) {
        throw std::runtime_error("PrepStampOp: missing or inconsistent arrival monotonic anchor");
    }
    meta->set(kPreparedMonotonicMetadata, prepared_ns);

    const int64_t frame_number = meta->get<int64_t>("frame_number", -1);
    const cudaStream_t stream = op_input.receive_cuda_stream("input");
    const bool timing_valid = meta->get<bool>("frame_prep_timing_started", false) &&
        frame_number >= 0 && timing_.has_value() && timing_.get() &&
        timing_.get()->end(static_cast<uint64_t>(frame_number), stream);
    meta->set("frame_prep_timing_completed", timing_valid);

    op_output.set_cuda_stream(stream, "output");
    op_output.emit(maybe_message.value(), "output");
}

} // namespace determinism_lab
