/*
 * All-pairs N-body step used as a *tunable heavy critical kernel* for the Determinism Lab.
 *
 * Why N-body: work per frame is exactly N^2 interactions (~20 FLOP each) with no
 * data-dependent branching, so the kernel's own runtime is deterministic -- essential when
 * the whole point is measuring externally-induced jitter. N is the tuning dial: latency
 * scales quadratically, so a slider over N sweeps from "trivial" to "misses the frame budget".
 *
 * Frame coupling: the camera ROI mean is fed in as a device pointer and modulates a small
 * impulse, so the simulation is genuinely driven by sensor data (the critical path stays a
 * real sensor->compute path, not an unrelated benchmark bolted next to it).
 */

#include <cstdint>

#include <cuda_runtime.h>

namespace determinism_lab {

namespace {

    constexpr int kBlock = 256;

    __device__ __forceinline__ float lcg_next(uint32_t& s)
    {
        s = 1664525u * s + 1013904223u;
        return static_cast<float>(s >> 8) * (1.0f / 16777216.0f);
    }

    // Deterministic initial state (fixed seed => identical every run, so runs are comparable).
    __global__ void nbody_init_kernel(float4* pos, float4* vel, int n_padded, int n)
    {
        const int i = blockIdx.x * blockDim.x + threadIdx.x;
        if (i >= n_padded) {
            return;
        }
        uint32_t s = 1664525u * static_cast<uint32_t>(i) + 12345u;
        const float x = lcg_next(s) * 2.0f - 1.0f;
        const float y = lcg_next(s) * 2.0f - 1.0f;
        const float z = lcg_next(s) * 2.0f - 1.0f;
        // Padding bodies carry zero mass: they exert no force, so a padded N is physically
        // identical to the exact N while keeping the tile loop branch-free.
        const float m = (i < n) ? (0.5f + lcg_next(s)) : 0.0f;
        pos[i] = make_float4(x, y, z, m);
        vel[i] = make_float4(0.0f, 0.0f, 0.0f, 0.0f);
    }

    // Classic shared-memory tiled all-pairs force accumulation + integration.
    __global__ void nbody_step_kernel(const float4* __restrict__ pos_in,
        float4* __restrict__ pos_out, float4* __restrict__ vel, int n_padded, float dt,
        float softening, const float* __restrict__ frame_seed)
    {
        __shared__ float4 tile[kBlock];
        const int i = blockIdx.x * blockDim.x + threadIdx.x;
        const float4 p = pos_in[i];
        float ax = 0.0f, ay = 0.0f, az = 0.0f;

        for (int base = 0; base < n_padded; base += kBlock) {
            tile[threadIdx.x] = pos_in[base + threadIdx.x];
            __syncthreads();
#pragma unroll 8
            for (int j = 0; j < kBlock; ++j) {
                const float rx = tile[j].x - p.x;
                const float ry = tile[j].y - p.y;
                const float rz = tile[j].z - p.z;
                const float d2 = rx * rx + ry * ry + rz * rz + softening;
                const float inv = rsqrtf(d2);
                const float w = tile[j].w * inv * inv * inv;
                ax += rx * w;
                ay += ry * w;
                az += rz * w;
            }
            __syncthreads();
        }

        // Sensor coupling: scaled way down so it perturbs without destabilizing the sim.
        const float impulse = (frame_seed != nullptr) ? (*frame_seed) * 1.0e-9f : 0.0f;
        float4 v = vel[i];
        v.x = (v.x + (ax + impulse) * dt) * 0.9999f; // mild damping keeps long runs bounded
        v.y = (v.y + ay * dt) * 0.9999f;
        v.z = (v.z + az * dt) * 0.9999f;
        vel[i] = v;
        pos_out[i] = make_float4(p.x + v.x * dt, p.y + v.y * dt, p.z + v.z * dt, p.w);
    }

    // O(N) reduction to a single float (total kinetic energy). Keeping the result ONE float
    // means the instrumentation's D2H readback stays identical to the ROI-mean kernel, so the
    // two workloads are directly comparable end to end.
    __global__ void nbody_reduce_kernel(const float4* __restrict__ pos,
        const float4* __restrict__ vel, int n_padded, float* __restrict__ out)
    {
        __shared__ float partial[kBlock];
        float sum = 0.0f;
        for (int i = threadIdx.x; i < n_padded; i += kBlock) {
            const float4 v = vel[i];
            sum += pos[i].w * (v.x * v.x + v.y * v.y + v.z * v.z);
        }
        partial[threadIdx.x] = sum;
        __syncthreads();
        for (int s = kBlock / 2; s > 0; s >>= 1) {
            if (static_cast<int>(threadIdx.x) < s) {
                partial[threadIdx.x] += partial[threadIdx.x + s];
            }
            __syncthreads();
        }
        if (threadIdx.x == 0) {
            *out = 0.5f * partial[0];
        }
    }

} // anonymous namespace

int nbody_block_size() { return kBlock; }

void launch_nbody_init(float4* pos, float4* vel, int n_padded, int n, cudaStream_t stream)
{
    nbody_init_kernel<<<n_padded / kBlock, kBlock, 0, stream>>>(pos, vel, n_padded, n);
}

void launch_nbody_step(const float4* pos_in, float4* pos_out, float4* vel, int n_padded, float dt,
    float softening, const float* frame_seed, cudaStream_t stream)
{
    nbody_step_kernel<<<n_padded / kBlock, kBlock, 0, stream>>>(
        pos_in, pos_out, vel, n_padded, dt, softening, frame_seed);
}

void launch_nbody_reduce(
    const float4* pos, const float4* vel, int n_padded, float* out, cudaStream_t stream)
{
    nbody_reduce_kernel<<<1, kBlock, 0, stream>>>(pos, vel, n_padded, out);
}

} // namespace determinism_lab
