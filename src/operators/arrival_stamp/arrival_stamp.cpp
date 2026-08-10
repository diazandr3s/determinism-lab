#include "arrival_stamp.hpp"

#include <stdexcept>

#include "common/timestamp_contract.hpp"

namespace determinism_lab {

void ArrivalStampOp::setup(holoscan::OperatorSpec& spec)
{
    // Pass the frame through untouched; we only annotate metadata.
    spec.input<holoscan::gxf::Entity>("input");
    spec.output<holoscan::gxf::Entity>("output");
    spec.param(timing_, "timing", "Frame preparation timing",
        "Shared CUDA-event timing pool");
    spec.param(cuda_stream_pool_, "cuda_stream_pool", "CudaStreamPool",
        "Optional CUDA stream pool used when the input does not already carry a stream",
        std::shared_ptr<holoscan::CudaStreamPool>(nullptr));
}

void ArrivalStampOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& /*context*/)
{
    auto maybe_message = op_input.receive<holoscan::gxf::Entity>("input");
    if (!maybe_message) {
        throw std::runtime_error("ArrivalStampOp: no input message received");
    }

    auto meta = metadata();
    if (!meta) {
        throw std::runtime_error("ArrivalStampOp: metadata dictionary is unavailable");
    }

    // Read MONOTONIC first and REALTIME immediately afterward. They form one anchor pair: t1 is
    // serialized as epoch time for compatibility with FPGA PTP stamps, while all host durations
    // use the monotonic half. A wall-clock step after this point cannot change t1->tf or tf->t2.
    const int64_t received_monotonic_ns = read_clock_ns(CLOCK_MONOTONIC, "ArrivalStampOp");
    const int64_t received_realtime_ns = read_clock_ns(CLOCK_REALTIME, "ArrivalStampOp");
    int64_t received_s = 0;
    int64_t received_ns = 0;
    set_epoch_parts(received_realtime_ns, received_s, received_ns);

    // Hololink packet receivers already attach vendor-defined received_s/received_ns values.
    // This operator deliberately owns the benchmark t1 boundary, so replace exactly that pair
    // without weakening the application-wide duplicate-key policy for any other metadata.  A
    // partial upstream pair is corruption, not a value we should silently normalize.
    const bool upstream_received_s = meta->has_key("received_s");
    const bool upstream_received_ns = meta->has_key("received_ns");
    if (upstream_received_s != upstream_received_ns) {
        throw std::runtime_error("ArrivalStampOp: incomplete upstream received timestamp");
    }
    if (upstream_received_s
        && (!meta->erase("received_s") || !meta->erase("received_ns"))) {
        throw std::runtime_error("ArrivalStampOp: could not replace upstream received timestamp");
    }
    meta->set("received_s", received_s);
    meta->set("received_ns", received_ns);
    meta->set(kArrivalMonotonicMetadata, received_monotonic_ns);

    // Synthetic t0/tm originate in CLOCK_MONOTONIC so pacing and transport spans survive NTP/PTP
    // wall-clock adjustments. Project them onto this exact t1 realtime anchor before publishing
    // the legacy wire fields; their differences remain purely monotonic.
    const int64_t synthetic_t0
        = meta->get<int64_t>(kSyntheticT0MonotonicMetadata, 0);
    const int64_t synthetic_tm
        = meta->get<int64_t>(kSyntheticTmMonotonicMetadata, 0);
    if ((synthetic_t0 == 0) != (synthetic_tm == 0)) {
        throw std::runtime_error("ArrivalStampOp: incomplete synthetic monotonic timestamps");
    }
    if (synthetic_t0 != 0) {
        if (synthetic_t0 > synthetic_tm || synthetic_tm > received_monotonic_ns) {
            throw std::runtime_error("ArrivalStampOp: inconsistent synthetic monotonic ordering");
        }
        int64_t projected_t0 = 0;
        int64_t projected_tm = 0;
        if (!project_monotonic_to_realtime(received_realtime_ns, received_monotonic_ns,
                synthetic_t0, projected_t0)
            || !project_monotonic_to_realtime(received_realtime_ns, received_monotonic_ns,
                synthetic_tm, projected_tm)) {
            throw std::runtime_error("ArrivalStampOp: synthetic timestamp projection overflow");
        }
        int64_t seconds = 0;
        int64_t nanoseconds = 0;
        set_epoch_parts(projected_t0, seconds, nanoseconds);
        meta->set("timestamp_s", seconds);
        meta->set("timestamp_ns", nanoseconds);
        set_epoch_parts(projected_tm, seconds, nanoseconds);
        meta->set("metadata_s", seconds);
        meta->set("metadata_ns", nanoseconds);
    }

    // Preserve a source-provided frame identity (HSB and synthetic). V4L2 does not provide one,
    // so only that path uses this local counter.
    if (meta->get<int64_t>("frame_number", -1) < 0) {
        meta->set("frame_number", frame_count_);
    }
    const int64_t frame_number = meta->get<int64_t>("frame_number", -1);
    const cudaStream_t stream = op_input.receive_cuda_stream("input");
    const bool timing_valid = timing_.has_value() && timing_.get() && frame_number >= 0 &&
        timing_.get()->begin(static_cast<uint64_t>(frame_number), stream);
    // Metadata uses the default insert-only policy. PrepStamp publishes a separate completion
    // key instead of overwriting this one, so instrumentation can fail closed without weakening
    // the application's metadata-collision guard.
    meta->set("frame_prep_timing_started", timing_valid);
    frame_count_++;

    op_output.set_cuda_stream(stream, "output");
    op_output.emit(maybe_message.value(), "output");
}

} // namespace determinism_lab
