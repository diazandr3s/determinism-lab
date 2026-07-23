/*
 * NullSinkOp: terminates the GPU-load branch. Receives the Depth Anything
 * inference output and discards it — the branch exists only to create GPU
 * contention against the critical branch; its result is never used.
 */

#ifndef DETERMINISM_LAB_OPERATORS_NULL_SINK_HPP
#define DETERMINISM_LAB_OPERATORS_NULL_SINK_HPP

#include <cstdint>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

class NullSinkOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(NullSinkOp)

    NullSinkOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

    int64_t count() const { return count_; }

private:
    int64_t count_ = 0;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_NULL_SINK_HPP
