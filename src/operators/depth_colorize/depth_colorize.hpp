/*
 * DepthColorizeOp: converts the Depth Anything float32 depth map into a
 * displayable RGBA8888 grayscale image for HolovizOp. Min-max normalizes the
 * depth over the whole frame, then writes gray = normalized*255 into R,G,B
 * (A=255). Runs on this operator's CUDA stream.
 *
 * Part of the Determinism Lab optional `--show-depth` viz branch (Act 1 demo).
 * Metadata is disabled by the app on this op (it lives on the metadata-off
 * Depth Anything load branch).
 */

#ifndef DETERMINISM_LAB_OPERATORS_DEPTH_COLORIZE_HPP
#define DETERMINISM_LAB_OPERATORS_DEPTH_COLORIZE_HPP

#include <cstdint>

#include <cuda_runtime.h>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

// Launches the min-max reduction + grayscale colorize kernels (in the .cu).
void launch_depth_colorize(const float* depth, int n, uint8_t* out_rgba, float* minmax_scratch,
    cudaStream_t stream);

class DepthColorizeOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(DepthColorizeOp)

    DepthColorizeOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void start() override;
    void stop() override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    // Ring of device RGBA8888 output buffers so a frame still being presented by
    // Holoviz is never overwritten by the next frame's result.
    static constexpr int kRingSize = 4;
    uint8_t* device_ring_[kRingSize] = { nullptr, nullptr, nullptr, nullptr };
    float* minmax_scratch_ = nullptr; // 2 floats (min,max), device memory
    int ring_index_ = 0;
    int allocated_pixels_ = 0; // pixels per ring buffer (0 until first frame)
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_DEPTH_COLORIZE_HPP
