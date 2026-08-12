/* BranchFlowGateOp removes upstream backpressure for an explicitly lossy branch. */
#ifndef DETERMINISM_LAB_OPERATORS_BRANCH_FLOW_HPP
#define DETERMINISM_LAB_OPERATORS_BRANCH_FLOW_HPP

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

class BranchFlowGateOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(BranchFlowGateOp)
    BranchFlowGateOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& input, holoscan::OutputContext& output,
        holoscan::ExecutionContext& context) override;
};

holoscan::IOSpec& branch_flow_input(
    holoscan::OperatorSpec& spec, const char* port, const char* prefix);

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_BRANCH_FLOW_HPP
