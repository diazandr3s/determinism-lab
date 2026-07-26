/*
 * CUDA kernel for RoiReduceOp: mean brightness of a centered ROI in a
 * single-channel uint16 image. Trivially cheap by design: one block.
 */

#include <cstdint>

#include <cuda_runtime.h>

namespace determinism_lab {

namespace {

    constexpr int kBlockSize = 256;

    __global__ void roi_mean_kernel(const uint16_t* __restrict__ image, int image_width,
        int roi_x, int roi_y, int roi_width, int roi_height, float* __restrict__ out_mean)
    {
        __shared__ float partial[kBlockSize];
        const int tid = threadIdx.x;
        const int n = roi_width * roi_height;
        float sum = 0.0f;
        for (int i = tid; i < n; i += blockDim.x) {
            const int ry = i / roi_width;
            const int rx = i - ry * roi_width;
            sum += static_cast<float>(image[(roi_y + ry) * image_width + (roi_x + rx)]);
        }
        partial[tid] = sum;
        __syncthreads();
        for (int stride = blockDim.x / 2; stride > 0; stride >>= 1) {
            if (tid < stride) {
                partial[tid] += partial[tid + stride];
            }
            __syncthreads();
        }
        if (tid == 0) {
            *out_mean = partial[0] / static_cast<float>(n);
        }
    }

} // anonymous namespace

void launch_roi_mean(const uint16_t* image, int height, int width, int roi_width,
    int roi_height, float* out_mean, cudaStream_t stream)
{
    const int roi_x = (width - roi_width) / 2;
    const int roi_y = (height - roi_height) / 2;
    roi_mean_kernel<<<1, kBlockSize, 0, stream>>>(
        image, width, roi_x, roi_y, roi_width, roi_height, out_mean);
}

namespace {

    // RGBA8888 uint8: mean of the RGB channels over the ROI. Same trivial one-block
    // reduction as the Bayer path; only the addressing/dtype differ.
    __global__ void roi_mean_rgba8_kernel(const uint8_t* __restrict__ image, int image_width,
        int roi_x, int roi_y, int roi_width, int roi_height, float* __restrict__ out_mean)
    {
        __shared__ float partial[kBlockSize];
        const int tid = threadIdx.x;
        const int n = roi_width * roi_height;
        float sum = 0.0f;
        for (int i = tid; i < n; i += blockDim.x) {
            const int ry = i / roi_width;
            const int rx = i - ry * roi_width;
            const uint8_t* px = image + (static_cast<size_t>(roi_y + ry) * image_width
                                            + (roi_x + rx))
                    * 4;
            sum += (static_cast<float>(px[0]) + static_cast<float>(px[1])
                       + static_cast<float>(px[2]))
                / 3.0f;
        }
        partial[tid] = sum;
        __syncthreads();
        for (int stride = blockDim.x / 2; stride > 0; stride >>= 1) {
            if (tid < stride) {
                partial[tid] += partial[tid + stride];
            }
            __syncthreads();
        }
        if (tid == 0) {
            *out_mean = partial[0] / static_cast<float>(n);
        }
    }

    // RGBA16 (uint16 x 4): what BayerDemosaicOp emits, i.e. what the critical kernel sees now
    // that frame preparation is on the measured path. Identical reduction to the RGBA8 kernel;
    // only the element type differs. Averaging R,G,B (ignoring alpha) keeps the result directly
    // comparable to the RGBA8 path's brightness figure.
    __global__ void roi_mean_rgba16_kernel(const uint16_t* __restrict__ image, int image_width,
        int roi_x, int roi_y, int roi_width, int roi_height, float* __restrict__ out_mean)
    {
        __shared__ float partial[kBlockSize];
        const int tid = threadIdx.x;
        const int n = roi_width * roi_height;
        float sum = 0.0f;
        for (int i = tid; i < n; i += blockDim.x) {
            const int ry = i / roi_width;
            const int rx = i - ry * roi_width;
            const uint16_t* px = image + (static_cast<size_t>(roi_y + ry) * image_width
                                             + (roi_x + rx))
                    * 4;
            sum += (static_cast<float>(px[0]) + static_cast<float>(px[1])
                       + static_cast<float>(px[2]))
                / 3.0f;
        }
        partial[tid] = sum;
        __syncthreads();
        for (int stride = blockDim.x / 2; stride > 0; stride >>= 1) {
            if (tid < stride) {
                partial[tid] += partial[tid + stride];
            }
            __syncthreads();
        }
        if (tid == 0) {
            *out_mean = partial[0] / static_cast<float>(n);
        }
    }

} // anonymous namespace

void launch_roi_mean_rgba16(const uint16_t* image, int height, int width, int roi_width,
    int roi_height, float* out_mean, cudaStream_t stream)
{
    const int roi_x = (width - roi_width) / 2;
    const int roi_y = (height - roi_height) / 2;
    roi_mean_rgba16_kernel<<<1, kBlockSize, 0, stream>>>(
        image, width, roi_x, roi_y, roi_width, roi_height, out_mean);
}

void launch_roi_mean_rgba8(const uint8_t* image, int height, int width, int roi_width,
    int roi_height, float* out_mean, cudaStream_t stream)
{
    const int roi_x = (width - roi_width) / 2;
    const int roi_y = (height - roi_height) / 2;
    roi_mean_rgba8_kernel<<<1, kBlockSize, 0, stream>>>(
        image, width, roi_x, roi_y, roi_width, roi_height, out_mean);
}

} // namespace determinism_lab
