#include "branch_flow.hpp"

#include <cstdlib>
#include <stdexcept>
#include <string>

namespace determinism_lab {

namespace {

std::string environment(const char* prefix, const char* suffix, const char* fallback)
{
    const std::string name = std::string("DETERMINISM_LAB_") + prefix + suffix;
    const char* value = std::getenv(name.c_str());
    return value == nullptr || *value == '\0' ? fallback : value;
}

int capacity_for(const char* prefix)
{
    const std::string value = environment(prefix, "_FLOW_CAPACITY", "1");
    size_t consumed = 0;
    int capacity = 0;
    try {
        capacity = std::stoi(value, &consumed);
    } catch (const std::exception&) {
        throw std::runtime_error(std::string(prefix) + " branch-flow capacity is not an integer");
    }
    if (consumed != value.size() || capacity < 1 || capacity > 64) {
        throw std::runtime_error(std::string(prefix) + " branch-flow capacity must be 1..64");
    }
    return capacity;
}

} // namespace

holoscan::IOSpec& branch_flow_input(
    holoscan::OperatorSpec& spec, const char* port, const char* prefix)
{
    const std::string mode = environment(prefix, "_FLOW", "backpressure");
    const int capacity = capacity_for(prefix);
    holoscan::IOSpec::QueuePolicy policy = holoscan::IOSpec::QueuePolicy::kFault;
    if (mode == "drop_new") {
        policy = holoscan::IOSpec::QueuePolicy::kReject;
    } else if (mode == "keep_latest") {
        policy = holoscan::IOSpec::QueuePolicy::kPop;
    } else if (mode != "backpressure") {
        throw std::runtime_error(std::string(prefix) + " branch-flow mode is invalid");
    }
    // Queue capacity and execution batch size are separate axes. Holoscan otherwise raises the
    // default MessageAvailable min_size to capacity, turning buffering into batching.
    return spec.input<holoscan::gxf::Entity>(
                   port, holoscan::IOSpec::IOSize(capacity), policy)
        .condition(holoscan::ConditionType::kMessageAvailable,
            holoscan::Arg("min_size", uint64_t { 1 }));
}

void BranchFlowGateOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::gxf::Entity>("input");
    // This gate is created only for an explicitly lossy mode. Removing the affordable condition
    // lets its lightweight compute run while the role receiver is full; kReject/kPop on that
    // receiver then implements drop-new/keep-latest rather than stalling the sibling branch.
    spec.output<holoscan::gxf::Entity>("output").condition(holoscan::ConditionType::kNone);
}

void BranchFlowGateOp::compute(holoscan::InputContext& input, holoscan::OutputContext& output,
    holoscan::ExecutionContext& /*context*/)
{
    auto message = input.receive<holoscan::gxf::Entity>("input");
    if (message) {
        output.emit(message.value(), "output");
    }
}

} // namespace determinism_lab
