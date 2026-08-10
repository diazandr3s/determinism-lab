#include "instrumentation.hpp"

#include <time.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <string>

#include <cuda_runtime.h>

#include "common/timestamp_contract.hpp"
#include "common/statistics.hpp"

namespace determinism_lab {

namespace {

    inline void cuda_check(cudaError_t result, const char* what)
    {
        if (result != cudaSuccess) {
            throw std::runtime_error(std::string(what) + ": " + cudaGetErrorString(result));
        }
    }

    bool timestamp_parts_valid(int64_t seconds, int64_t nanoseconds, bool allow_absent)
    {
        if (seconds == 0 && nanoseconds == 0) {
            return allow_absent;
        }
        if (seconds <= 0 || nanoseconds < 0 || nanoseconds >= kNanosecondsPerSecond) {
            return false;
        }
        const int64_t max_seconds
            = std::numeric_limits<int64_t>::max() / kNanosecondsPerSecond;
        const int64_t max_remainder
            = std::numeric_limits<int64_t>::max() % kNanosecondsPerSecond;
        return seconds < max_seconds || (seconds == max_seconds && nanoseconds <= max_remainder);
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
        auto percentile = [&](size_t value) {
            const size_t index = nearest_rank_index(n, value);
            return static_cast<double>(deltas_ns[index]) / 1e3;
        };
        Stats s;
        s.min_us = static_cast<double>(deltas_ns.front()) / 1e3;
        s.mean_us = (sum / static_cast<double>(n)) / 1e3;
        s.p50_us = percentile(50);
        s.p99_us = percentile(99);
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
    spec.param(timing_, "timing", "Frame preparation timing",
        "Shared CUDA-event timing pool");
}

void InstrumentationOp::start()
{
    records_.reserve(static_cast<size_t>(record_capacity_.get()) + 16);
    if (result_sync_.get()) {
        cuda_check(cudaMallocHost(reinterpret_cast<void**>(&pinned_roi_mean_), sizeof(float)),
            "cudaMallocHost(InstrumentationOp roi_mean)");
    }
    frame_count_ = 0;
    missing_timestamp_count_ = 0;
    invalid_metadata_count_ = 0;
    summary_printed_ = false;

    ring_.assign(kRingSize, MetricsRecord {});
    ring_head_.store(0);
    ring_tail_.store(0);
    drops_.store(0);
    write_failed_.store(false);

    write_enabled_ = false;
    if (!metrics_file_.get().empty()) {
        file_ = std::fopen(metrics_file_.get().c_str(), "wb");
        if (file_ == nullptr) {
            throw std::runtime_error(
                "InstrumentationOp: cannot open requested metrics file " + metrics_file_.get());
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
    running_.store(false);
    if (writer_.joinable()) {
        writer_.join();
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
    // Host-only diagnostics and published spans use CLOCK_MONOTONIC. Epoch values are projected
    // later from the frame's t1 anchor; no wall-clock read occurs after ArrivalStampOp.
    const int64_t t_entry_monotonic_ns
        = read_clock_ns(CLOCK_MONOTONIC, "InstrumentationOp entry");

    auto maybe_tensor_map = op_input.receive<holoscan::TensorMap>("input");
    if (!maybe_tensor_map || maybe_tensor_map->empty()) {
        throw std::runtime_error("InstrumentationOp: no input tensor received");
    }
    const auto& tensor = maybe_tensor_map->begin()->second;
    if (write_failed_.load(std::memory_order_acquire)) {
        throw std::runtime_error("InstrumentationOp: metrics writer failed; run is incomplete");
    }

    // Guard against a null/empty metadata dictionary (a known intermittent GXF
    // metadata-handling issue on HSB samples can otherwise segfault here).
    auto meta = metadata();
    int64_t timestamp_s = 0, timestamp_ns = 0, received_s = 0, received_ns = 0;
    int64_t frame_number = -1, metadata_s = 0, metadata_ns = 0, ai_ns = 0;
    int64_t arrival_monotonic_ns = 0, prepared_monotonic_ns = 0;
    bool frame_prep_timing_valid = false;
    if (meta) {
        timestamp_s = meta->get<int64_t>("timestamp_s", 0);
        timestamp_ns = meta->get<int64_t>("timestamp_ns", 0);
        received_s = meta->get<int64_t>("received_s", 0);
        received_ns = meta->get<int64_t>("received_ns", 0);
        metadata_s = meta->get<int64_t>("metadata_s", 0);
        metadata_ns = meta->get<int64_t>("metadata_ns", 0);
        frame_number = meta->get<int64_t>("frame_number", -1);
        arrival_monotonic_ns = meta->get<int64_t>(kArrivalMonotonicMetadata, 0);
        prepared_monotonic_ns = meta->get<int64_t>(kPreparedMonotonicMetadata, 0);
        frame_prep_timing_valid = meta->get<bool>("frame_prep_timing_completed", false);
    }

    // t0/tm are legitimately absent on V4L2, but t1 and a non-negative frame id are required on
    // every source. Do not cast -1 to uint64_t or turn missing timestamps into epoch-sized gaps.
    const bool t0_present = timestamp_s != 0 || timestamp_ns != 0;
    const bool tm_present = metadata_s != 0 || metadata_ns != 0;
    const bool metadata_valid = meta && frame_number >= 0
        && timestamp_parts_valid(timestamp_s, timestamp_ns, true)
        && timestamp_parts_valid(received_s, received_ns, false)
        && timestamp_parts_valid(metadata_s, metadata_ns, true)
        && (!tm_present || t0_present) && arrival_monotonic_ns > 0
        && prepared_monotonic_ns >= arrival_monotonic_ns && ai_ns >= 0;
    if (!metadata_valid) {
        if (frame_number >= 0 && timing_.has_value() && timing_.get()) {
            timing_.get()->cancel(static_cast<uint64_t>(frame_number));
        }
        invalid_metadata_count_++;
        frame_count_++;
        if (invalid_metadata_count_ <= 5) {
            std::fprintf(stderr,
                "InstrumentationOp: dropping frame with invalid metadata "
                "(frame=%lld t0=%lld.%09lld tm=%lld.%09lld t1=%lld.%09lld "
                "arrival_mono=%lld prepared_mono=%lld)\n",
                static_cast<long long>(frame_number), static_cast<long long>(timestamp_s),
                static_cast<long long>(timestamp_ns), static_cast<long long>(metadata_s),
                static_cast<long long>(metadata_ns), static_cast<long long>(received_s),
                static_cast<long long>(received_ns),
                static_cast<long long>(arrival_monotonic_ns),
                static_cast<long long>(prepared_monotonic_ns));
        }
        return;
    }

    const cudaStream_t stream = op_input.receive_cuda_stream("input");
    float roi_mean = std::numeric_limits<float>::quiet_NaN();
    int64_t t_before_sync_monotonic_ns
        = read_clock_ns(CLOCK_MONOTONIC, "InstrumentationOp before sync");
    // A/B: with result_sync (default) t2 waits for the D2H (result resident on host). Without it,
    // do not even enqueue a copy into the one pinned destination: reading or reusing that buffer
    // before an asynchronous copy completes is a CPU/GPU data race. The no-sync result is
    // deliberately unavailable (NaN) and t2 means critical-op dispatch observed downstream.
    if (result_sync_.get()) {
        cuda_check(cudaMemcpyAsync(pinned_roi_mean_, tensor->data(), sizeof(float),
                       cudaMemcpyDeviceToHost, stream),
            "cudaMemcpyAsync(roi_mean)");
        t_before_sync_monotonic_ns
            = read_clock_ns(CLOCK_MONOTONIC, "InstrumentationOp before sync");
        cuda_check(cudaStreamSynchronize(stream), "cudaStreamSynchronize");
        roi_mean = *pinned_roi_mean_;
    }

    const int64_t t2_monotonic_ns
        = read_clock_ns(CLOCK_MONOTONIC, "InstrumentationOp result");
    int64_t frame_prep_gpu_ns = 0;
    if (result_sync_.get() && frame_prep_timing_valid && timing_.has_value() && timing_.get()) {
        timing_.get()->consume(static_cast<uint64_t>(frame_number), frame_prep_gpu_ns);
    } else if (timing_.has_value() && timing_.get()) {
        timing_.get()->cancel(static_cast<uint64_t>(frame_number));
    }
    const int64_t t0_ns = timestamp_s * kNanosecondsPerSecond + timestamp_ns;
    const int64_t t1_ns = received_s * kNanosecondsPerSecond + received_ns;
    // Source-specific payload-complete stamp. The sidecar says whether this is an HSB FPGA
    // end-of-frame point, a synthetic producer point, or absent; interpretation is never inferred
    // from the shared record layout.
    const int64_t tm_ns = metadata_s * kNanosecondsPerSecond + metadata_ns;
    int64_t tf_ns = 0;
    int64_t t2_ns = 0;
    // AI is intentionally a separate MetricsRecord stream in BOTH topologies. Its completion is
    // asynchronous to this critical frame, so copying an unkeyed "latest" AI value here would
    // attach one AI inference to many unrelated critical records. Zero means absent on this
    // stream; AiBenchmarkOp publishes the frame-correlated AI sample independently.
    if (!t0_present) {
        missing_timestamp_count_++;
    }

    // Every host-only ordering check is against raw CLOCK_MONOTONIC values. Project tf/t2 only
    // after those checks, using the paired t1 realtime anchor. Missing anchors are invalid; there
    // is intentionally no fallback to vendor received_* or a fresh realtime sample.
    const bool monotonic_order_valid = prepared_monotonic_ns <= t_entry_monotonic_ns
        && t_entry_monotonic_ns <= t_before_sync_monotonic_ns
        && t_before_sync_monotonic_ns <= t2_monotonic_ns;
    const bool projection_valid
        = project_monotonic_to_realtime(t1_ns, arrival_monotonic_ns,
              prepared_monotonic_ns, tf_ns)
        && project_monotonic_to_realtime(
            t1_ns, arrival_monotonic_ns, t2_monotonic_ns, t2_ns);
    // t0/tm share the FPGA clock on HSB and the same projected monotonic anchor on synthetic.
    // Cross-domain t1 ordering is deliberately not asserted for HSB.
    if (!monotonic_order_valid || !projection_valid || t2_ns < t1_ns || tf_ns < t1_ns
        || tf_ns > t2_ns || (tm_ns != 0 && tm_ns < t0_ns)) {
        invalid_metadata_count_++;
        frame_count_++;
        if (invalid_metadata_count_ <= 5) {
            std::fprintf(stderr,
                "InstrumentationOp: dropping frame %lld with inconsistent monotonic timing\n",
                static_cast<long long>(frame_number));
        }
        return;
    }

    // Producer side of the SPSC ring: fixed store, no allocation, no syscalls.
    if (write_enabled_) {
        const uint64_t head = ring_head_.load(std::memory_order_relaxed);
        const uint64_t tail = ring_tail_.load(std::memory_order_acquire);
        if (head - tail < kRingSize) {
            uint32_t roi_bits;
            std::memcpy(&roi_bits, &roi_mean, sizeof(roi_bits));
            MetricsRecord& slot = ring_[head & (kRingSize - 1)];
            slot.frame_idx = static_cast<uint64_t>(frame_number);
            slot.t0_ns = t0_ns;
            slot.t1_ns = t1_ns;
            slot.tf_ns = tf_ns;
            slot.t2_ns = t2_ns;
            slot.ai_ns = ai_ns;
            // Source payload stamp. Its source-specific clock/semantics come from the sidecar.
            slot.tm_ns = tm_ns;
            slot.frame_prep_gpu_ns = frame_prep_gpu_ns;
            slot.aux = (static_cast<uint64_t>(drops_.load(std::memory_order_relaxed)) << 32)
                | roi_bits;
            ring_head_.store(head + 1, std::memory_order_release);
        } else {
            drops_.fetch_add(1, std::memory_order_relaxed);
        }
    }

    if (records_.size() < records_.capacity()) {
        records_.push_back({ frame_number, t0_ns, t1_ns, t2_ns, roi_mean });
    }
    frame_count_++;

    // Spike-triggered breakdown (rare -> no flood): where does a compute spike live?
    //   upstream (t1->entry) = receive to this op = CSI/Bayer + ROI-reduce + host scheduling
    //   gpu_sync_wait (before_sync->t2) = stream drain (ROI kernel + D2H) blocked behind the GPU
    constexpr double kSpikeThresholdUs = 4000.0;
    if (double(t2_monotonic_ns - arrival_monotonic_ns) / 1e3 > kSpikeThresholdUs) {
        std::printf("SPIKE frame %6ld: t2-t1=%9.1f us | upstream(t1->entry)=%9.1f  launch=%7.1f  "
                    "gpu_sync_wait=%9.1f us  (drops=%u)\n",
            static_cast<long>(frame_number),
            double(t2_monotonic_ns - arrival_monotonic_ns) / 1e3,
            double(t_entry_monotonic_ns - arrival_monotonic_ns) / 1e3,
            double(t_before_sync_monotonic_ns - t_entry_monotonic_ns) / 1e3,
            double(t2_monotonic_ns - t_before_sync_monotonic_ns) / 1e3,
            drops_.load(std::memory_order_relaxed));
        std::fflush(stdout);
    }

    if ((frame_count_ % print_every_.get()) == 1 || print_every_.get() == 1) {
        // Base line is common to every source. Cross/source-domain differences are observations;
        // only the sidecar can qualify their clock and event semantics.
        std::printf("frame %6ld (source %ld): t2-t1=%9.1f us  roi=%.1f",
            static_cast<long>(frame_count_), static_cast<long>(frame_number),
            static_cast<double>(t2_ns - t1_ns) / 1e3, static_cast<double>(roi_mean));
        if (t0_present) {
            std::printf("  | obs(t1-t0)=%9.1f us  obs(t2-t0)=%9.1f us",
                static_cast<double>(t1_ns - t0_ns) / 1e3,
                static_cast<double>(t2_ns - t0_ns) / 1e3);
        }
        if (tm_ns > 0 && t0_ns > 0) {
            std::printf("  | source(t0->tm)=%9.1f us  obs(tm->t1)=%9.1f us",
                static_cast<double>(tm_ns - t0_ns) / 1e3, static_cast<double>(t1_ns - tm_ns) / 1e3);
        }
        // Experimental handoff diagnostics around an asynchronous enqueue boundary. Their sum is
        // the comparison-grade t1->t2 host path; neither component is kernel-only evidence.
        if (tf_ns > 0) {
            std::printf("  | to_prep_enqueue(t1->tf)=%8.1f us  enqueue_to_result(tf->t2)=%8.1f us",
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
    // Drain the ring and append fixed 72-byte MetricsRecord to the run file. The
    // The controller dashboard tails this file over SSH. Flush after each drain so `tail -f`
    // sees records promptly.
    while (running_.load(std::memory_order_relaxed)) {
        uint64_t tail = ring_tail_.load(std::memory_order_relaxed);
        uint64_t head = ring_head_.load(std::memory_order_acquire);
        bool wrote = false;
        while (tail < head) {
            const MetricsRecord& rec = ring_[tail & (kRingSize - 1)];
            if (std::fwrite(&rec, sizeof(MetricsRecord), 1, file_) != 1) {
                write_failed_.store(true, std::memory_order_release);
                running_.store(false, std::memory_order_relaxed);
                break;
            }
            wrote = true;
            tail++;
            ring_tail_.store(tail, std::memory_order_release);
            head = ring_head_.load(std::memory_order_acquire);
        }
        if (wrote) {
            if (std::fflush(file_) != 0) {
                write_failed_.store(true, std::memory_order_release);
                running_.store(false, std::memory_order_relaxed);
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(8));
    }
    // final drain
    uint64_t tail = ring_tail_.load(std::memory_order_relaxed);
    const uint64_t head = ring_head_.load(std::memory_order_acquire);
    for (; tail < head && !write_failed_.load(std::memory_order_relaxed); ++tail) {
        if (std::fwrite(&ring_[tail & (kRingSize - 1)], sizeof(MetricsRecord), 1, file_) != 1) {
            write_failed_.store(true, std::memory_order_release);
        }
    }
    if (!write_failed_.load(std::memory_order_relaxed) && std::fflush(file_) != 0) {
        write_failed_.store(true, std::memory_order_release);
    }
    if (write_failed_.load(std::memory_order_relaxed)) {
        std::fprintf(stderr, "InstrumentationOp: metrics write failed; run is incomplete\n");
    }
}

void InstrumentationOp::print_summary() const
{
    std::vector<int64_t> t1_t0, t2_t1, t2_t0;
    t1_t0.reserve(records_.size());
    t2_t1.reserve(records_.size());
    t2_t0.reserve(records_.size());
    for (const auto& r : records_) {
        if (r.t1_ns == 0 || r.t2_ns < r.t1_ns) {
            continue;
        }
        t2_t1.push_back(r.t2_ns - r.t1_ns);
        if (r.t0_ns != 0) {
            t1_t0.push_back(r.t1_ns - r.t0_ns);
            t2_t0.push_back(r.t2_ns - r.t0_ns);
        }
    }
    std::printf("\n==== critical_path latency summary ====\n");
    std::printf("frames processed: %ld, recorded: %zu, valid host spans: %zu, missing sensor timestamps: %ld, invalid metadata: %ld, ring drops: %u\n",
        static_cast<long>(frame_count_), records_.size(), t2_t1.size(),
        static_cast<long>(missing_timestamp_count_),
        static_cast<long>(invalid_metadata_count_),
        drops_.load(std::memory_order_relaxed));
    if (t2_t1.empty()) {
        std::printf("no frames with valid timestamps; no stats.\n");
        std::fflush(stdout);
        return;
    }
    const size_t host_n = t2_t1.size();
    std::printf("t0/tm = source-specific or absent (see sidecar); "
                "t1 = post-receiver host observation; t2 = %s\n",
        result_sync_.get() ? "synchronized critical result"
                           : "unsynchronized dispatch observation (invalid for comparison)");
    if (!t1_t0.empty()) {
        Stats s01 = compute_stats(t1_t0);
        print_stats_line("t1-t0", s01, t1_t0.size());
    }
    Stats s12 = compute_stats(t2_t1);
    print_stats_line("t2-t1", s12, host_n);
    if (!t2_t0.empty()) {
        Stats s02 = compute_stats(t2_t0);
        print_stats_line("t2-t0", s02, t2_t0.size());
    }
    std::printf("=============================================\n");
    std::fflush(stdout);
}

} // namespace determinism_lab
