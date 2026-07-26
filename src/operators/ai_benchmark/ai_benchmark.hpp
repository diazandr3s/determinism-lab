/*
 * AI-branch benchmark: the fourth Determinism Lab measurement.
 *
 * Measures the soft-real-time branch end to end -- frame entering the AI branch to inference
 * output ready on the GPU -- so the demo can show the AI workload's own latency against the
 * 16.7 ms frame budget, not just its effect on the critical path.
 *
 * WHY A SHARED RESOURCE AND NOT METADATA: the whole AI branch runs with enable_metadata(false),
 * because a second metadata consumer downstream of the arrival stamp races
 * MetadataDictionary::update under the multithreaded scheduler. Publishing the AI latency through
 * metadata would reintroduce exactly that bug. Instead the two ops share an AiLatencyChannel
 * resource: the entry op pushes a timestamp, the exit op pops it and publishes the delta, and
 * InstrumentationOp reads the latest value directly. No metadata involved.
 *
 * ORDERING ASSUMPTION: the channel is a FIFO. The AI branch is a linear chain, so frames enter
 * and leave in order and push/pop stay paired. If the branch ever fans out or reorders, this
 * pairing breaks and the ring must become keyed by frame index instead.
 */

#ifndef DETERMINISM_LAB_OPERATORS_AI_BENCHMARK_HPP
#define DETERMINISM_LAB_OPERATORS_AI_BENCHMARK_HPP

#include <atomic>
#include <cstdint>
#include <vector>

#include <cstdio>

#include <holoscan/holoscan.hpp>

#include "common/metrics_wire.hpp"

namespace determinism_lab {

// Lock-free SPSC hand-off between the two AI-branch stamp points.
class AiLatencyChannel : public holoscan::Resource {
public:
    HOLOSCAN_RESOURCE_FORWARD_ARGS(AiLatencyChannel)

    AiLatencyChannel() = default;

    void push_entry(int64_t ns);
    // Returns the matching entry timestamp, or 0 if the ring is empty (frame dropped upstream).
    int64_t pop_entry();

    void set_latency(int64_t ns) { latest_latency_ns_.store(ns, std::memory_order_relaxed); }
    int64_t latency() const { return latest_latency_ns_.load(std::memory_order_relaxed); }

private:
    static constexpr uint64_t kRingSize = 64; // power of two
    std::vector<int64_t> ring_ = std::vector<int64_t>(kRingSize, 0);
    std::atomic<uint64_t> head_ { 0 };
    std::atomic<uint64_t> tail_ { 0 };
    std::atomic<int64_t> latest_latency_ns_ { 0 };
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
// summary, which is the only AI reporting available in the distributed build (where this op runs
// in a separate process with no InstrumentationOp to hand the value to).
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
    // When the AI branch runs in its OWN process (the distributed topology) there is no
    // InstrumentationOp to hand the value to, so it writes its own metrics file next to the
    // critical one and the dashboard picks it up over ssh -- exactly like the main stream.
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
