#include "instrumentation.hpp"

#include <time.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <string>

#include <cuda_runtime.h>

namespace determinism_lab {

namespace {

    constexpr int64_t kNsPerSecond = 1000000000LL;

    inline void cuda_check(cudaError_t result, const char* what)
    {
        if (result != cudaSuccess) {
            throw std::runtime_error(std::string(what) + ": " + cudaGetErrorString(result));
        }
    }

    struct Stats {
        double min_us, mean_us, p50_us, p99_us, max_us;
    };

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
        Stats s;
        s.min_us = static_cast<double>(deltas_ns.front()) / 1e3;
        s.mean_us = (sum / static_cast<double>(n)) / 1e3;
        s.p50_us = quantile(0.50);
        s.p99_us = quantile(0.99);
        s.max_us = static_cast<double>(deltas_ns.back()) / 1e3;
        return s;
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
        "Per-frame records to preallocate for the stdout summary", int64_t { 600 });
    spec.param(print_every_, "print_every", "PrintEvery", "Print one line every N frames",
        int64_t { 60 });
    spec.param(metrics_file_, "metrics_file", "MetricsFile",
        "Per-run .bin path for the metrics stream (empty = disabled)", std::string {});
    spec.param(result_sync_, "result_sync", "ResultSync",
        "Block on the D2H sync so t2 = result-on-host (true), or skip it (false)", true);
    spec.param(ai_channel_, "ai_channel", "AiChannel",
        "Shared AI-branch latency channel (optional; absent in the distributed build)",
        std::shared_ptr<AiLatencyChannel> {});
}

void InstrumentationOp::start()
{
    records_.reserve(static_cast<size_t>(record_capacity_.get()) + 16);
    cuda_check(cudaMallocHost(reinterpret_cast<void**>(&pinned_roi_mean_), sizeof(float)),
        "cudaMallocHost(InstrumentationOp roi_mean)");
    frame_count_ = 0;
    missing_timestamp_count_ = 0;
    summary_printed_ = false;

    ring_.assign(kRingSize, MetricsRecord {});
    ring_head_.store(0);
    ring_tail_.store(0);
    drops_.store(0);

    write_enabled_ = false;
    if (!metrics_file_.get().empty()) {
        file_ = std::fopen(metrics_file_.get().c_str(), "wb");
        if (file_ == nullptr) {
            std::fprintf(stderr, "InstrumentationOp: cannot open %s; metrics stream disabled\n",
                metrics_file_.get().c_str());
        } else {
            write_enabled_ = true;
            running_.store(true);
            writer_ = std::thread(&InstrumentationOp::writer_loop, this);
            std::printf("InstrumentationOp: writing metrics to %s\n",
                metrics_file_.get().c_str());
        }
    }
}

void InstrumentationOp::stop()
{
    if (running_.load()) {
        running_.store(false);
        if (writer_.joinable()) {
            writer_.join();
        }
    }
    if (file_ != nullptr) {
        std::fclose(file_);
        file_ = nullptr;
    }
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
    // Stamp op entry (host clock) so a spike can be split into host-pipeline time (t1->entry)
    // vs the GPU stream-drain wait (below).
    struct timespec entry_ts;
    clock_gettime(CLOCK_REALTIME, &entry_ts);
    const int64_t t_entry_ns = int64_t(entry_ts.tv_sec) * kNsPerSecond + int64_t(entry_ts.tv_nsec);

    auto maybe_tensor_map = op_input.receive<holoscan::TensorMap>("input");
    if (!maybe_tensor_map || maybe_tensor_map->empty()) {
        throw std::runtime_error("InstrumentationOp: no input tensor received");
    }
    const auto& tensor = maybe_tensor_map->begin()->second;

    // Guard against a null/empty metadata dictionary (a known intermittent GXF
    // metadata-handling issue on HSB samples can otherwise segfault here).
    auto meta = metadata();
    int64_t timestamp_s = 0, timestamp_ns = 0, received_s = 0, received_ns = 0, frame_number = -1;
    int64_t metadata_s = 0, metadata_ns = 0, prepared_s = 0, prepared_ns = 0, ai_ns = 0;
    if (meta) {
        timestamp_s = meta->get<int64_t>("timestamp_s", 0);
        timestamp_ns = meta->get<int64_t>("timestamp_ns", 0);
        received_s = meta->get<int64_t>("received_s", 0);
        received_ns = meta->get<int64_t>("received_ns", 0);
        metadata_s = meta->get<int64_t>("metadata_s", 0);
        metadata_ns = meta->get<int64_t>("metadata_ns", 0);
        frame_number = meta->get<int64_t>("frame_number", -1);
        // tf: set by PrepStampOp between ingestion and the critical kernel. Absent (0) when the
        // pipeline has no prep stage, in which case the whole t1->t2 span stays attributed to
        // compute rather than being split on a guess.
        prepared_s = meta->get<int64_t>("prepared_s", 0);
        prepared_ns = meta->get<int64_t>("prepared_ns", 0);
        // AI-branch latency for this frame, published by AiBenchmarkOp when the antagonist runs
        // in THIS process. In the distributed build the AI branch is a separate process and
        // reports separately, so this stays 0.
        ai_ns = meta->get<int64_t>("ai_latency_ns", 0);
    }

    const cudaStream_t stream = op_input.receive_cuda_stream("input");
    cuda_check(cudaMemcpyAsync(pinned_roi_mean_, tensor->data(), sizeof(float),
                   cudaMemcpyDeviceToHost, stream),
        "cudaMemcpyAsync(roi_mean)");
    struct timespec bsync_ts;
    clock_gettime(CLOCK_REALTIME, &bsync_ts);
    const int64_t t_before_sync_ns
        = int64_t(bsync_ts.tv_sec) * kNsPerSecond + int64_t(bsync_ts.tv_nsec);
    // A/B: with result_sync (default) t2 waits for the D2H (result resident on host); without it
    // t2 is stamped right after launching the async copy (critical op dispatch done).
    if (result_sync_.get()) {
        cuda_check(cudaStreamSynchronize(stream), "cudaStreamSynchronize");
    }

    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    const int64_t t2_ns = int64_t(now.tv_sec) * kNsPerSecond + int64_t(now.tv_nsec);
    const int64_t t0_ns = timestamp_s * kNsPerSecond + timestamp_ns;
    const int64_t t1_ns = received_s * kNsPerSecond + received_ns;
    // FPGA end-of-frame (metadata packet formation): splits transport (t1-t0) into
    // FPGA readout (t0->tm) vs transmit + host receiver wake-up (tm->t1).
    const int64_t tm_ns = metadata_s * kNsPerSecond + metadata_ns;
    const int64_t tf_ns
        = (prepared_s || prepared_ns) ? prepared_s * kNsPerSecond + prepared_ns : 0;
    // The AI branch publishes through the shared channel when it lives in this process. In the
    // distributed build it is a separate process, so this stays 0 and the dashboard shows the AI
    // row as unavailable rather than inventing a value.
    if (ai_channel_.has_value() && ai_channel_.get()) {
        ai_ns = ai_channel_.get()->latency();
    }
    if ((timestamp_s == 0) && (timestamp_ns == 0)) {
        missing_timestamp_count_++;
    }

    // Producer side of the SPSC ring: fixed store, no allocation, no syscalls.
    const uint64_t head = ring_head_.load(std::memory_order_relaxed);
    const uint64_t tail = ring_tail_.load(std::memory_order_acquire);
    if (head - tail < kRingSize) {
        uint32_t roi_bits;
        std::memcpy(&roi_bits, pinned_roi_mean_, sizeof(roi_bits));
        MetricsRecord& slot = ring_[head & (kRingSize - 1)];
        slot.frame_idx = static_cast<uint64_t>(frame_number);
        slot.t0_ns = t0_ns;
        slot.t1_ns = t1_ns;
        slot.tf_ns = tf_ns;
        slot.t2_ns = t2_ns;
        slot.ai_ns = ai_ns;
        // v3: the bridge's own end-of-frame stamp. Same clock as t0, so the dashboard can show a
        // drift-free readout time and isolate the one cross-clock hop that cannot be trusted.
        slot.tm_ns = tm_ns;
        slot.aux = (static_cast<uint64_t>(drops_.load(std::memory_order_relaxed)) << 32)
            | roi_bits;
        ring_head_.store(head + 1, std::memory_order_release);
    } else {
        drops_.fetch_add(1, std::memory_order_relaxed);
    }

    if (records_.size() < records_.capacity()) {
        records_.push_back({ frame_number, t0_ns, t1_ns, t2_ns, *pinned_roi_mean_ });
    }
    frame_count_++;

    // Spike-triggered breakdown (rare -> no flood): where does a compute spike live?
    //   upstream (t1->entry) = receive to this op = CSI/Bayer + ROI-reduce + host scheduling
    //   gpu_sync_wait (before_sync->t2) = stream drain (ROI kernel + D2H) blocked behind the GPU
    constexpr double kSpikeThresholdUs = 4000.0;
    if (double(t2_ns - t1_ns) / 1e3 > kSpikeThresholdUs) {
        std::printf("SPIKE frame %6ld: t2-t1=%9.1f us | upstream(t1->entry)=%9.1f  launch=%7.1f  "
                    "gpu_sync_wait=%9.1f us  (drops=%u)\n",
            static_cast<long>(frame_number), double(t2_ns - t1_ns) / 1e3,
            double(t_entry_ns - t1_ns) / 1e3, double(t_before_sync_ns - t_entry_ns) / 1e3,
            double(t2_ns - t_before_sync_ns) / 1e3, drops_.load(std::memory_order_relaxed));
        std::fflush(stdout);
    }

    if ((frame_count_ % print_every_.get()) == 1 || print_every_.get() == 1) {
        // Base line is common to both builds. The FPGA-readout vs transmit split only
        // makes sense when the FPGA end-of-frame stamp is present (HSB/RoCE path); the
        // Spark V4L2 path has no t0/metadata, so we omit the split there.
        std::printf(
            "frame %6ld (hsb %ld): t1-t0=%9.1f us  t2-t1=%9.1f us  t2-t0=%9.1f us  roi=%.1f",
            static_cast<long>(frame_count_), static_cast<long>(frame_number),
            static_cast<double>(t1_ns - t0_ns) / 1e3, static_cast<double>(t2_ns - t1_ns) / 1e3,
            static_cast<double>(t2_ns - t0_ns) / 1e3, static_cast<double>(*pinned_roi_mean_));
        if (tm_ns > 0 && t0_ns > 0) {
            std::printf("  | readout(t0->tm)=%9.1f us  xmit+host(tm->t1)=%9.1f us",
                static_cast<double>(tm_ns - t0_ns) / 1e3, static_cast<double>(t1_ns - tm_ns) / 1e3);
        }
        // The two host-clock spans, printed separately now that frame preparation is measured:
        // prep = unpack + demosaic (ingestion), compute = the application kernel.
        if (tf_ns > 0) {
            std::printf("  | prep(t1->tf)=%8.1f us  compute(tf->t2)=%8.1f us",
                static_cast<double>(tf_ns - t1_ns) / 1e3,
                static_cast<double>(t2_ns - tf_ns) / 1e3);
        }
        if (ai_ns > 0) {
            std::printf("  | ai=%8.1f us", static_cast<double>(ai_ns) / 1e3);
        }
        std::printf("\n");
        std::fflush(stdout);
    }
}

void InstrumentationOp::writer_loop()
{
    // Drain the ring and append fixed 56-byte MetricsRecord to the run file. The
    // Mac dashboard tails this file over SSH. Flush after each drain so `tail -f`
    // sees records promptly.
    while (running_.load(std::memory_order_relaxed)) {
        uint64_t tail = ring_tail_.load(std::memory_order_relaxed);
        uint64_t head = ring_head_.load(std::memory_order_acquire);
        bool wrote = false;
        while (tail < head) {
            const MetricsRecord& rec = ring_[tail & (kRingSize - 1)];
            std::fwrite(&rec, sizeof(MetricsRecord), 1, file_);
            wrote = true;
            tail++;
            ring_tail_.store(tail, std::memory_order_release);
            head = ring_head_.load(std::memory_order_acquire);
        }
        if (wrote) {
            std::fflush(file_);
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(8));
    }
    // final drain
    uint64_t tail = ring_tail_.load(std::memory_order_relaxed);
    const uint64_t head = ring_head_.load(std::memory_order_acquire);
    for (; tail < head; ++tail) {
        std::fwrite(&ring_[tail & (kRingSize - 1)], sizeof(MetricsRecord), 1, file_);
    }
    std::fflush(file_);
}

void InstrumentationOp::print_summary() const
{
    std::vector<int64_t> t1_t0, t2_t1, t2_t0;
    t1_t0.reserve(records_.size());
    t2_t1.reserve(records_.size());
    t2_t0.reserve(records_.size());
    for (const auto& r : records_) {
        if ((r.t0_ns == 0) || (r.t1_ns == 0)) {
            continue;
        }
        t1_t0.push_back(r.t1_ns - r.t0_ns);
        t2_t1.push_back(r.t2_ns - r.t1_ns);
        t2_t0.push_back(r.t2_ns - r.t0_ns);
    }
    std::printf("\n==== critical_under_load latency summary ====\n");
    std::printf("frames processed: %ld, recorded: %zu, valid timestamps: %zu, ring drops: %u\n",
        static_cast<long>(frame_count_), records_.size(), t1_t0.size(),
        drops_.load(std::memory_order_relaxed));
    if (t1_t0.empty()) {
        std::printf("no frames with valid timestamps; no stats.\n");
        std::fflush(stdout);
        return;
    }
    const size_t n = t1_t0.size();
    Stats s01 = compute_stats(t1_t0), s12 = compute_stats(t2_t1), s02 = compute_stats(t2_t0);
    std::printf("t0 = PTP at FPGA (bench-unreliable absolute), t1 = host receive, t2 = ROI ready\n");
    print_stats_line("t1-t0", s01, n);
    print_stats_line("t2-t1", s12, n);
    print_stats_line("t2-t0", s02, n);
    std::printf("=============================================\n");
    std::fflush(stdout);
}

} // namespace determinism_lab
