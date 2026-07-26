#include "ai_benchmark.hpp"

#include <algorithm>
#include <cstdio>
#include <ctime>

#include <cuda_runtime.h>

namespace determinism_lab {
namespace {
constexpr int64_t kNsPerSecond = 1000000000LL;

int64_t now_ns()
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return int64_t(ts.tv_sec) * kNsPerSecond + int64_t(ts.tv_nsec);
}
} // namespace

void AiLatencyChannel::push_entry(int64_t ns)
{
    const uint64_t head = head_.load(std::memory_order_relaxed);
    const uint64_t tail = tail_.load(std::memory_order_acquire);
    if (head - tail >= kRingSize) {
        return; // consumer has fallen far behind; drop rather than block the AI branch
    }
    ring_[head & (kRingSize - 1)] = ns;
    head_.store(head + 1, std::memory_order_release);
}

int64_t AiLatencyChannel::pop_entry()
{
    const uint64_t tail = tail_.load(std::memory_order_relaxed);
    if (tail == head_.load(std::memory_order_acquire)) {
        return 0;
    }
    const int64_t v = ring_[tail & (kRingSize - 1)];
    tail_.store(tail + 1, std::memory_order_release);
    return v;
}

void AiStampOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::gxf::Entity>("input");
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
    if (channel_.has_value() && channel_.get()) {
        channel_.get()->push_entry(now_ns());
    }
    op_output.emit(msg.value(), "output");
}

void AiBenchmarkOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::gxf::Entity>("input");
    spec.param(channel_, "channel", "Channel", "Shared AI latency channel");
    spec.param(print_every_, "print_every", "Print every", "Frames between summaries",
        int64_t { 300 });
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
    cudaStreamSynchronize(stream);

    const int64_t entry_ns = channel_.has_value() && channel_.get()
        ? channel_.get()->pop_entry()
        : 0;
    if (entry_ns == 0) {
        return; // unpaired frame (ring overflow upstream); skip rather than report a bogus delta
    }
    const int64_t latency_ns = now_ns() - entry_ns;
    if (channel_.has_value() && channel_.get()) {
        channel_.get()->set_latency(latency_ns);
    }

    samples_.push_back(double(latency_ns) / 1e3);
    frames_++;
    const int64_t every = print_every_.has_value() ? print_every_.get() : 300;
    if (every > 0 && (frames_ % every) == 0 && !samples_.empty()) {
        std::vector<double> v = samples_;
        std::sort(v.begin(), v.end());
        const double p50 = v[v.size() / 2];
        const double p99 = v[(v.size() * 99) / 100];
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
