/*
 * The frame generator.
 *
 * A real fill, not a memset, and the pattern depends on the frame index. Both matter:
 *
 *   - a memset would make `--sim-transport memory` look free, so the floor case would be measuring
 *     nothing but kernel launch overhead
 *   - a constant frame would give RoiReduceOp the same mean and NBodyOp the same seed every frame,
 *     which would quietly turn the "sensor -> compute" path into a compute path with a sensor-
 *     shaped hole in it. The dial that varies the critical kernel's input would stop varying.
 *
 * The pattern is a pair of moving gradients. Cheap (a few flops per pixel, memory-bound as a real
 * frame is), and it sweeps the full 0-255 range so the ROI mean moves frame to frame the way a
 * real scene's does.
 */
#include <cstdint>

#include <cuda_runtime.h>

namespace determinism_lab {

namespace {

__global__ void synthetic_fill_kernel(
    uchar4* __restrict__ rgba, int width, int height, uint32_t frame_index)
{
    const int x = blockIdx.x * blockDim.x + threadIdx.x;
    const int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= width || y >= height) {
        return;
    }
    // Two gradients drifting in opposite directions, plus a frame-wide pedestal. Integer maths
    // only: this runs on the critical path, and it should cost what a memory-bound fill costs
    // rather than what transcendentals cost.
    const uint32_t fx = static_cast<uint32_t>(x) + frame_index;
    const uint32_t fy = static_cast<uint32_t>(y) + (frame_index << 1);
    uchar4 px;
    px.x = static_cast<unsigned char>(fx & 0xFFu);
    px.y = static_cast<unsigned char>(fy & 0xFFu);
    px.z = static_cast<unsigned char>((fx ^ fy) & 0xFFu);
    px.w = 255;
    rgba[static_cast<size_t>(y) * width + x] = px;
}

} // namespace

void launch_synthetic_fill(
    uint8_t* rgba, int width, int height, uint32_t frame_index, cudaStream_t stream)
{
    const dim3 block(32, 8);
    const dim3 grid((width + block.x - 1) / block.x, (height + block.y - 1) / block.y);
    synthetic_fill_kernel<<<grid, block, 0, stream>>>(
        reinterpret_cast<uchar4*>(rgba), width, height, frame_index);
}

} // namespace determinism_lab
