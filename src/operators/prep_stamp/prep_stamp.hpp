/*
 * PrepStampOp -- stamps tf, the boundary between frame PREPARATION and critical COMPUTE.
 *
 * Sits between the ingestion chain (CSI unpack + demosaic) and the application kernel, so the
 * measured path decomposes into two host-clock spans instead of one:
 *
 *   t1 -> tf   frame preparation : unpack + demosaic. Ingestion work every camera application
 *                                  pays and nobody chooses. Not application logic.
 *   tf -> t2   critical compute  : the application kernel. What the determinism story is about.
 *
 * Before this existed, CsiToBayer ran inside t1->t2, so "critical compute" silently included
 * ingestion work and the headline number meant something other than its name.
 */

#ifndef DETERMINISM_LAB_OPERATORS_PREP_STAMP_HPP
#define DETERMINISM_LAB_OPERATORS_PREP_STAMP_HPP

#include <cstdint>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

class PrepStampOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(PrepStampOp)

    PrepStampOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_PREP_STAMP_HPP
