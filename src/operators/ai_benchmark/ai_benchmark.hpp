/*
 * AI accepted-work benchmark.
 *
 * Measures from topology-local admission to inference output ready on the GPU. In the
 * single-process graph admission is before the workload; in the distributed AI role it is after
 * UCXX receive. Upstream sender/network drops are outside the latter boundary, so distributed
 * values are experimental accepted-work evidence, not cross-topology end-to-end latency.
 *
 * WHY A SHARED RESOURCE AND NOT METADATA: the whole AI branch runs with enable_metadata(false),
 * because a second metadata consumer downstream of the arrival stamp races
 * MetadataDictionary::update under the multithreaded scheduler. Publishing the AI latency through
 * metadata would reintroduce exactly that bug. Instead the two ops share an AiLatencyChannel
 * resource: the entry op reserves one frame and records a CLOCK_MONOTONIC timestamp, and the
 * exit op consumes that exact reservation and publishes the delta to the AI stream. No metadata
 * or wall-clock arithmetic is involved.
 *
 * CORRESPONDENCE CONTRACT: at most ONE frame is in the measured AI branch. If inference is still
 * busy, AiStampOp drops the new branch input before emitting it. This is intentional soft-real-
 * time latest-frame behaviour and, more importantly, makes correspondence fail closed: queue
 * overflow can never shift an old entry timestamp onto a newer inference result. If a downstream
 * stage loses the reserved frame, the reservation remains occupied and all later inputs are
 * dropped instead of producing falsely paired samples.
 */

#ifndef DETERMINISM_LAB_OPERATORS_AI_BENCHMARK_HPP
#define DETERMINISM_LAB_OPERATORS_AI_BENCHMARK_HPP

#include <atomic>
#include <cstdint>
#include <mutex>
#include <vector>

#include <cstdio>

#include <holoscan/holoscan.hpp>

#include "common/metrics_wire.hpp"

namespace determinism_lab {

struct AiFrameStamp {
    uint64_t frame_idx = 0; // accepted AI-sample sequence; contiguous by wire contract
    int64_t entry_ns = 0;
    uint64_t cumulative_drops = 0; // snapshotted before admission reopens
};

// Single-frame hand-off between the two AI-branch stamp points. A single outstanding
// reservation is the only bounded design that stays correlated if an intermediate stage drops a
// frame and there is no metadata path through TensorRT with which to key the result. A tiny mutex
// linearizes rejection accounting with completion so counter endpoints cannot drift across
// accepted samples while pop reopens admission.
class AiLatencyChannel : public holoscan::Resource {
public:
    HOLOSCAN_RESOURCE_FORWARD_ARGS(AiLatencyChannel)

    AiLatencyChannel() = default;

    // Returns false without reserving a timestamp when one inference is already outstanding.
    // The caller must not emit that input into the AI branch on false.
    bool try_push_entry(int64_t ns);
    // Returns false if no frame is outstanding. On success, releases admission for the next one.
    bool pop_entry(AiFrameStamp& out);

    uint64_t admission_drops() const
    {
        return admission_drops_.load(std::memory_order_relaxed);
    }

private:
    AiFrameStamp slot_ {};
    // 0 = empty, 1 = producer is filling slot_, 2 = ready for the consumer.
    std::atomic<uint8_t> state_ { 0 };
    std::atomic<uint64_t> accepted_ { 0 };
    std::atomic<uint64_t> admission_drops_ { 0 };
    std::mutex mutex_;
};

// Placed at the head of the AI branch: records when the frame entered.
class AiStampOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(AiStampOp)

    AiStampOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    holoscan::Parameter<std::shared_ptr<AiLatencyChannel>> channel_;
};

// Placed at the tail of the AI branch, after inference. Synchronises the inference stream so the
// number means "output actually ready", then publishes the latency. Also prints a periodic
// summary and an independent metrics stream. Both topologies use that stream: AI completion is
// asynchronous to critical completion, so it cannot honestly be embedded in a critical record.
class AiBenchmarkOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(AiBenchmarkOp)

    AiBenchmarkOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    holoscan::Parameter<std::shared_ptr<AiLatencyChannel>> channel_;
    holoscan::Parameter<int64_t> print_every_;
    // Independent AI-only stream next to the critical stream; used in both topologies.
    holoscan::Parameter<std::string> metrics_file_;
    std::vector<double> samples_;
    std::vector<MetricsRecord> pending_;
    std::FILE* file_ = nullptr;
    int64_t frames_ = 0;

public:
    void start() override;
    void stop() override;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_AI_BENCHMARK_HPP
