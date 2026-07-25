/*
 * NBodyReflexOp: a *tunable heavy* critical-path kernel for the Determinism Lab.
 *
 * Stands in for a compute-hungry safety reflex (e.g. trajectory prediction over N tracked
 * obstacles). Per frame it runs one all-pairs N-body step; work is exactly N^2 interactions
 * with no data-dependent branching, so its own runtime is deterministic and `--bodies N` is a
 * clean dial from "trivial" to "misses the frame budget".
 *
 * The camera frame drives the simulation: the ROI mean of the incoming frame (same reduction
 * RoiReduceOp uses) is computed on-stream and fed to the step kernel as a small impulse, so
 * this remains a genuine sensor->compute path.
 *
 * Emits ONE float (total kinetic energy), exactly like RoiReduceOp emits one float, so the
 * InstrumentationOp tail (D2H of 4 bytes + t2 stamp) is byte-identical between the two
 * workloads and their latencies are directly comparable.
 */

#ifndef DETERMINISM_LAB_OPERATORS_NBODY_REFLEX_HPP
#define DETERMINISM_LAB_OPERATORS_NBODY_REFLEX_HPP

#include <cstdint>

#include <cuda_runtime.h>

#include <holoscan/holoscan.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>

namespace determinism_lab {

int nbody_block_size();
void launch_nbody_init(float4* pos, float4* vel, int n_padded, int n, cudaStream_t stream);
void launch_nbody_step(const float4* pos_in, float4* pos_out, float4* vel, int n_padded, float dt,
    float softening, const float* frame_seed, cudaStream_t stream);
void launch_nbody_reduce(
    const float4* pos, const float4* vel, int n_padded, float* out, cudaStream_t stream);

class NBodyReflexOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(NBodyReflexOp)

    NBodyReflexOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void start() override;
    void stop() override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    holoscan::Parameter<int32_t> bodies_;
    holoscan::Parameter<int32_t> roi_width_;
    holoscan::Parameter<int32_t> roi_height_;
    // Optional (K3): binds this operator's kernels to a green-context SM partition.
    holoscan::Parameter<std::shared_ptr<holoscan::CudaStreamPool>> cuda_stream_pool_;

    int n_ = 0; // requested body count
    int n_padded_ = 0; // rounded up to a multiple of the block size
    float4* pos_[2] = { nullptr, nullptr }; // ping-pong position buffers
    float4* vel_ = nullptr;
    float* frame_seed_ = nullptr; // device float: ROI mean of the current frame
    int cur_ = 0;

    // Small ring so a result still in flight downstream is never overwritten (mirrors
    // RoiReduceOp).
    static constexpr int kRingSize = 8;
    float* device_ring_ = nullptr;
    int ring_index_ = 0;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_NBODY_REFLEX_HPP
