#include "instrumentation.hpp"

#include <time.h>

#include <algorithm>
#include <cstdio>
#include <stdexcept>
#include <string>

#include <cuda_runtime.h>

namespace determinism_lab {

namespace {

    constexpr int64_t kNsPerSecond = 1000000000LL;

    inline void cuda_check(cudaError_t result, const char* what)
    {
        if (result != cudaSuccess) {
            throw std::runtime_error(
                std::string(what) + ": " + cudaGetErrorString(result));
        }
    }

    struct Stats {
        double min_us;
        double mean_us;
        double p50_us;
        double p99_us;
        double max_us;
    };

    // `deltas_ns` is sorted ascending on return.
    Stats compute_stats(std::vector<int64_t>& deltas_ns)
    {
        std::sort(deltas_ns.begin(), deltas_ns.end());
        const size_t n = deltas_ns.size();
        double sum = 0.0;
        for (int64_t v : deltas_ns) {
            sum += static_cast<double>(v);
        }
        auto quantile = [&](double q) {
            const size_t index = static_cast<size_t>(q * static_cast<double>(n - 1) + 0.5);
            return static_cast<double>(deltas_ns[index]) / 1e3;
        };
        Stats stats;
        stats.min_us = static_cast<double>(deltas_ns.front()) / 1e3;
        stats.mean_us = (sum / static_cast<double>(n)) / 1e3;
        stats.p50_us = quantile(0.50);
        stats.p99_us = quantile(0.99);
        stats.max_us = static_cast<double>(deltas_ns.back()) / 1e3;
        return stats;
    }

    void print_stats_line(const char* name, Stats const& s, size_t n)
    {
        std::printf("  %-8s n=%zu  min=%10.1f  mean=%10.1f  p50=%10.1f  p99=%10.1f  max=%10.1f  (us)\n",
            name, n, s.min_us, s.mean_us, s.p50_us, s.p99_us, s.max_us);
    }

} // anonymous namespace

void InstrumentationOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::TensorMap>("input");
    spec.param(record_capacity_, "record_capacity", "RecordCapacity",
        "Number of per-frame records to preallocate", int64_t { 600 });
    spec.param(print_every_, "print_every", "PrintEvery",
        "Print one per-frame line every N frames", int64_t { 60 });
}

void InstrumentationOp::start()
{
    records_.reserve(static_cast<size_t>(record_capacity_.get()) + 16);
    cuda_check(cudaMallocHost(reinterpret_cast<void**>(&pinned_roi_mean_), sizeof(float)),
        "cudaMallocHost(InstrumentationOp roi_mean)");
    frame_count_ = 0;
    missing_timestamp_count_ = 0;
    summary_printed_ = false;
}

void InstrumentationOp::stop()
{
    if (!summary_printed_) {
        print_summary();
        summary_printed_ = true;
    }
    if (pinned_roi_mean_) {
        cudaFreeHost(pinned_roi_mean_);
        pinned_roi_mean_ = nullptr;
    }
}

void InstrumentationOp::compute(holoscan::InputContext& op_input,
    holoscan::OutputContext& /*op_output*/, holoscan::ExecutionContext& /*context*/)
{
    auto maybe_tensor_map = op_input.receive<holoscan::TensorMap>("input");
    if (!maybe_tensor_map || maybe_tensor_map->empty()) {
        throw std::runtime_error("InstrumentationOp: no input tensor received");
    }
    const auto& tensor = maybe_tensor_map->begin()->second;

    // t0/t1 from the app metadata published by RoceReceiverOp. The operator's
    // metadata dictionary is merged from the incoming message during
    // receive(), so this must come after op_input.receive().
    auto meta = metadata();
    const int64_t timestamp_s = meta->get<int64_t>("timestamp_s", 0);
    const int64_t timestamp_ns = meta->get<int64_t>("timestamp_ns", 0);
    const int64_t received_s = meta->get<int64_t>("received_s", 0);
    const int64_t received_ns = meta->get<int64_t>("received_ns", 0);
    const int64_t frame_number = meta->get<int64_t>("frame_number", -1);

    const cudaStream_t stream = op_input.receive_cuda_stream("input");

    // Make the ROI result available on the host, then take t2.
    cuda_check(cudaMemcpyAsync(pinned_roi_mean_, tensor->data(), sizeof(float),
                   cudaMemcpyDeviceToHost, stream),
        "cudaMemcpyAsync(roi_mean)");
    cuda_check(cudaStreamSynchronize(stream), "cudaStreamSynchronize");

    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    const int64_t t2_ns = int64_t(now.tv_sec) * kNsPerSecond + int64_t(now.tv_nsec);

    const int64_t t0_ns = timestamp_s * kNsPerSecond + timestamp_ns;
    const int64_t t1_ns = received_s * kNsPerSecond + received_ns;
    if ((timestamp_s == 0) && (timestamp_ns == 0)) {
        missing_timestamp_count_++;
    }

    if (records_.size() < records_.capacity()) {
        records_.push_back({ frame_number, t0_ns, t1_ns, t2_ns, *pinned_roi_mean_ });
    }
    frame_count_++;

    if ((frame_count_ % print_every_.get()) == 1 || print_every_.get() == 1) {
        std::printf(
            "frame %6ld (hsb frame_number %ld): t1-t0=%9.1f us  t2-t1=%9.1f us  t2-t0=%9.1f us  roi_mean=%.1f\n",
            static_cast<long>(frame_count_), static_cast<long>(frame_number),
            static_cast<double>(t1_ns - t0_ns) / 1e3, static_cast<double>(t2_ns - t1_ns) / 1e3,
            static_cast<double>(t2_ns - t0_ns) / 1e3, static_cast<double>(*pinned_roi_mean_));
        std::fflush(stdout);
    }
}

void InstrumentationOp::print_summary() const
{
    std::vector<int64_t> t1_t0;
    std::vector<int64_t> t2_t1;
    std::vector<int64_t> t2_t0;
    t1_t0.reserve(records_.size());
    t2_t1.reserve(records_.size());
    t2_t0.reserve(records_.size());
    for (const auto& r : records_) {
        if ((r.t0_ns == 0) || (r.t1_ns == 0)) {
            continue; // frame without valid receiver timestamps
        }
        t1_t0.push_back(r.t1_ns - r.t0_ns);
        t2_t1.push_back(r.t2_ns - r.t1_ns);
        t2_t0.push_back(r.t2_ns - r.t0_ns);
    }

    std::printf("\n==== critical_under_load latency summary ====\n");
    std::printf("frames processed: %ld, recorded: %zu, with valid timestamps: %zu, missing FPGA timestamp: %ld\n",
        static_cast<long>(frame_count_), records_.size(), t1_t0.size(),
        static_cast<long>(missing_timestamp_count_));
    if (t1_t0.empty()) {
        std::printf("no frames with valid timestamps; no stats.\n");
        std::fflush(stdout);
        return;
    }
    const size_t n = t1_t0.size();
    Stats s_t1_t0 = compute_stats(t1_t0);
    Stats s_t2_t1 = compute_stats(t2_t1);
    Stats s_t2_t0 = compute_stats(t2_t0);
    std::printf("t0 = PTP at FPGA (frame start), t1 = host receive, t2 = host after ROI result\n");
    print_stats_line("t1-t0", s_t1_t0, n);
    print_stats_line("t2-t1", s_t2_t1, n);
    print_stats_line("t2-t0", s_t2_t0, n);
    std::printf("=============================================\n");
    std::fflush(stdout);
}

} // namespace determinism_lab
