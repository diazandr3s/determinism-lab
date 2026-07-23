/*
 * RoiReduceOp: computes the mean brightness of a centered ROI from a
 * Bayer-domain uint16 image tensor, on this operator's CUDA stream.
 * Emits a single-element float32 device tensor.
 *
 * Part of the Determinism Lab "critical" branch (Act 1 demo).
 */

#ifndef DETERMINISM_LAB_OPERATORS_ROI_REDUCE_HPP
#define DETERMINISM_LAB_OPERATORS_ROI_REDUCE_HPP

#include <cstdint>

#include <cuda_runtime.h>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

// Launches the ROI mean kernel (defined in roi_reduce_kernel.cu).
void launch_roi_mean(const uint16_t* image, int height, int width, int roi_width,
    int roi_height, float* out_mean, cudaStream_t stream);

class RoiReduceOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(RoiReduceOp)

    RoiReduceOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void start() override;
    void stop() override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    holoscan::Parameter<int32_t> roi_width_;
    holoscan::Parameter<int32_t> roi_height_;

    // Small ring of device floats so that a frame still in flight downstream
    // is never overwritten by the next frame's result.
    static constexpr int kRingSize = 8;
    float* device_ring_ = nullptr; // kRingSize floats, device memory
    int ring_index_ = 0;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_ROI_REDUCE_HPP
