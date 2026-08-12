#include "ai_benchmark.hpp"

#include "operators/branch_flow/branch_flow.hpp"

#include "common/statistics.hpp"

#include <algorithm>
#include <cstdio>
#include <ctime>
#include <stdexcept>
#include <string>

#include <cuda_runtime.h>

#include "common/timestamp_contract.hpp"

namespace determinism_lab {
namespace {
int64_t monotonic_now_ns()
{
    return read_clock_ns(CLOCK_MONOTONIC, "AI benchmark");
}

void cuda_check(cudaError_t result, const char* operation)
{
    if (result != cudaSuccess) {
        throw std::runtime_error(std::string(operation) + ": " + cudaGetErrorString(result));
    }
}
} // namespace

bool AiLatencyChannel::try_push_entry(int64_t ns)
{
    std::lock_guard<std::mutex> guard(mutex_);
    uint8_t expected = 0;
    if (!state_.compare_exchange_strong(
            expected, uint8_t { 1 }, std::memory_order_acquire, std::memory_order_relaxed)) {
        admission_drops_.fetch_add(1, std::memory_order_relaxed);
        return false;
    }
    const uint64_t frame_idx = accepted_.fetch_add(1, std::memory_order_relaxed);
    slot_ = { frame_idx, ns };
    state_.store(uint8_t { 2 }, std::memory_order_release);
    return true;
}

bool AiLatencyChannel::pop_entry(AiFrameStamp& out)
{
    std::lock_guard<std::mutex> guard(mutex_);
    if (state_.load(std::memory_order_acquire) != 2) {
        return false;
    }
    out = slot_;
    out.cumulative_drops = admission_drops_.load(std::memory_order_relaxed);
    state_.store(uint8_t { 0 }, std::memory_order_release);
    return true;
}

void AiStampOp::setup(holoscan::OperatorSpec& spec)
{
    branch_flow_input(spec, "input", "AI");
    spec.output<holoscan::gxf::Entity>("output");
    spec.param(channel_, "channel", "Channel", "Shared AI latency channel");
}

void AiStampOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& /*context*/)
{
    auto msg = op_input.receive<holoscan::gxf::Entity>("input");
    if (!msg) {
        return;
    }
    if (!channel_.has_value() || !channel_.get()) {
        throw std::runtime_error("AiStampOp: latency channel is unavailable");
    }
    if (!channel_.get()->try_push_entry(monotonic_now_ns())) {
        // Drop BEFORE inference. Emitting without a timestamp reservation would shift the FIFO
        // and attach an earlier frame's timestamp to this result, which is worse than no sample.
        const uint64_t drops = channel_.get()->admission_drops();
        if (drops <= 5 || (drops % 300) == 0) {
            HOLOSCAN_LOG_WARN(
                "AI admission: dropped frame {} while the previous inference was outstanding",
                drops);
        }
        return;
    }
    op_output.emit(msg.value(), "output");
}

void AiBenchmarkOp::setup(holoscan::OperatorSpec& spec)
{
    // Terminal consumer, deliberately: it syncs the inference stream and closes the ai_ns span.
    // When the depth viewer is also running it becomes a SECOND consumer of the inference output
    // (a fan-out), which keeps this operator's measurement point identical whether or not the
    // viewer is on -- see the call sites in both apps.
    spec.input<holoscan::gxf::Entity>("input");
    spec.param(channel_, "channel", "Channel", "Shared AI latency channel");
    spec.param(print_every_, "print_every", "Print every", "Frames between summaries",
        int64_t { 300 });
    spec.param(metrics_file_, "metrics_file", "MetricsFile",
        "Independent AI-only .bin stream (empty = disabled)",
        std::string {});
}

void AiBenchmarkOp::start()
{
    if (!metrics_file_.get().empty()) {
        file_ = std::fopen(metrics_file_.get().c_str(), "wb");
        if (file_ == nullptr) {
            throw std::runtime_error(
                "AiBenchmarkOp: cannot open requested metrics file " + metrics_file_.get());
        }
    }
    pending_.reserve(64);
}

void AiBenchmarkOp::stop()
{
    if (file_ != nullptr) {
        if (!pending_.empty()) {
            if (std::fwrite(pending_.data(), sizeof(MetricsRecord), pending_.size(), file_)
                != pending_.size()) {
                std::fprintf(stderr, "AiBenchmarkOp: final metrics write failed\n");
            }
        }
        if (std::fflush(file_) != 0) {
            std::fprintf(stderr, "AiBenchmarkOp: final metrics flush failed\n");
        }
        std::fclose(file_);
        file_ = nullptr;
    }
}

void AiBenchmarkOp::compute(holoscan::InputContext& op_input,
    holoscan::OutputContext& /*op_output*/, holoscan::ExecutionContext& /*context*/)
{
    auto msg = op_input.receive<holoscan::gxf::Entity>("input");
    if (!msg) {
        return;
    }

    // The inference output is produced asynchronously. Sync so "AI latency" means the result is
    // actually ready, matching how InstrumentationOp stamps t2 for the critical path -- otherwise
    // the two numbers would not be comparable.
    const cudaStream_t stream = op_input.receive_cuda_stream("input");
    cuda_check(cudaStreamSynchronize(stream), "AiBenchmarkOp cudaStreamSynchronize");

    AiFrameStamp stamp;
    if (!channel_.has_value() || !channel_.get() || !channel_.get()->pop_entry(stamp)
        || stamp.entry_ns <= 0) {
        // A completion without a reservation is never coerced into a sample. This should be
        // unreachable in the linear graph, but fail closed if a future graph change violates it.
        throw std::runtime_error(
            "AiBenchmarkOp: inference completion has no matching entry stamp");
    }
    const int64_t exit_ns = monotonic_now_ns();
    if (exit_ns < stamp.entry_ns) {
        throw std::runtime_error("AiBenchmarkOp: inconsistent monotonic entry/exit timestamps");
    }
    const int64_t latency_ns = exit_ns - stamp.entry_ns;

    samples_.push_back(double(latency_ns) / 1e3);
    frames_++;

    // Same fixed record as the critical stream so the dashboard parses both with one struct.
    // Only frame_idx and ai_ns are meaningful here; the t0/t1/tf/t2 fields belong to the
    // critical path, which this process does not observe, so they stay 0 rather than being
    // filled with something that looks like a measurement.
    if (file_ != nullptr) {
        MetricsRecord r {};
        r.frame_idx = stamp.frame_idx;
        r.ai_ns = latency_ns;
        // AI sample indices stay contiguous for the wire/evidence contract. Admission pressure is
        // still durable: aux carries the cumulative count of source frames intentionally skipped
        // while the previous soft-real-time inference was outstanding.
        r.aux = stamp.cumulative_drops;
        pending_.push_back(r);
        // Write every frame. This was batched 30-deep to avoid a syscall per frame, which sounded
        // frugal and was actually the wrong trade: at 60 fps it flushed only every ~0.5 s, so the
        // dashboard's AI chart advanced 6x more slowly than every other chart (61 updates per 30 s
        // against 358). One fixed-record fwrite per frame is nothing next to the ~8 ms of inference
        // this branch already does, and the branch is soft real-time by design anyway.
        if (!pending_.empty()) {
            if (std::fwrite(pending_.data(), sizeof(MetricsRecord), pending_.size(), file_)
                != pending_.size() || std::fflush(file_) != 0) {
                throw std::runtime_error("AiBenchmarkOp: metrics write failed; run is incomplete");
            }
            pending_.clear();
        }
    }
    const int64_t every = print_every_.has_value() ? print_every_.get() : 300;
    if (every > 0 && (frames_ % every) == 0 && !samples_.empty()) {
        std::vector<double> v = samples_;
        std::sort(v.begin(), v.end());
        const double p50 = v[nearest_rank_index(v.size(), 50)];
        const double p99 = v[nearest_rank_index(v.size(), 99)];
        // 16.7 ms = one frame period at 60 fps. The AI branch is frame-paced and deliberately
        // SOFT real-time, so exceeding the budget degrades only its own output -- that contrast
        // against the hard-real-time critical path is the point of the demo.
        std::printf("  AI branch n=%zu  p50=%9.1f  p99=%9.1f  max=%9.1f us  (%.0f%% of the "
                    "16.7 ms frame budget)\n",
            v.size(), p50, p99, v.back(), 100.0 * p50 / 16700.0);
        std::fflush(stdout);
        samples_.clear();
    }
}

} // namespace determinism_lab
