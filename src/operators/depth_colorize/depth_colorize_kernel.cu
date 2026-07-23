/*
 * CUDA kernels for DepthColorizeOp: min-max normalize a float depth map and
 * write an RGBA8888 grayscale image for Holoviz. Cheap by design (the point of
 * the viz branch is Holoviz's GPU graphics load, not this conversion).
 */

#include <cfloat>
#include <cstdint>

#include <cuda_runtime.h>

namespace determinism_lab {

namespace {

    constexpr int kBlockSize = 256;

    // Single-block reduction: min and max over all n depth values.
    __global__ void minmax_kernel(
        const float* __restrict__ depth, int n, float* __restrict__ out_minmax)
    {
        __shared__ float smin[kBlockSize];
        __shared__ float smax[kBlockSize];
        const int tid = threadIdx.x;
        float lmin = FLT_MAX;
        float lmax = -FLT_MAX;
        for (int i = tid; i < n; i += blockDim.x) {
            const float v = depth[i];
            lmin = fminf(lmin, v);
            lmax = fmaxf(lmax, v);
        }
        smin[tid] = lmin;
        smax[tid] = lmax;
        __syncthreads();
        for (int stride = blockDim.x / 2; stride > 0; stride >>= 1) {
            if (tid < stride) {
                smin[tid] = fminf(smin[tid], smin[tid + stride]);
                smax[tid] = fmaxf(smax[tid], smax[tid + stride]);
            }
            __syncthreads();
        }
        if (tid == 0) {
            out_minmax[0] = smin[0];
            out_minmax[1] = smax[0];
        }
    }

    __global__ void colorize_kernel(const float* __restrict__ depth, int n,
        const float* __restrict__ minmax, uint8_t* __restrict__ rgba)
    {
        const float mn = minmax[0];
        float range = minmax[1] - mn;
        if (range <= 0.0f) {
            range = 1.0f;
        }
        const int start = blockIdx.x * blockDim.x + threadIdx.x;
        const int step = gridDim.x * blockDim.x;
        for (int i = start; i < n; i += step) {
            float nv = (depth[i] - mn) / range;
            nv = fminf(fmaxf(nv, 0.0f), 1.0f);
            const uint8_t g = static_cast<uint8_t>(nv * 255.0f);
            rgba[i * 4 + 0] = g;
            rgba[i * 4 + 1] = g;
            rgba[i * 4 + 2] = g;
            rgba[i * 4 + 3] = 255;
        }
    }

} // anonymous namespace

void launch_depth_colorize(
    const float* depth, int n, uint8_t* out_rgba, float* minmax_scratch, cudaStream_t stream)
{
    minmax_kernel<<<1, kBlockSize, 0, stream>>>(depth, n, minmax_scratch);
    const int blocks = (n + kBlockSize - 1) / kBlockSize;
    colorize_kernel<<<blocks, kBlockSize, 0, stream>>>(depth, n, minmax_scratch, out_rgba);
}

} // namespace determinism_lab
