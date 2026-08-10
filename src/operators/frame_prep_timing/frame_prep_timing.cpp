#include "frame_prep_timing.hpp"

#include <cmath>
#include <cstdio>
#include <stdexcept>

namespace determinism_lab {

FramePrepTimingPool::~FramePrepTimingPool()
{
    for (auto& slot : slots_) {
        if (slot.begin) cudaEventDestroy(slot.begin);
        if (slot.end) cudaEventDestroy(slot.end);
    }
}

bool FramePrepTimingPool::initialize_locked()
{
    if (initialized_) return true;
    if (initialization_failed_) return false;
    for (auto& slot : slots_) {
        if (cudaEventCreate(&slot.begin) != cudaSuccess ||
            cudaEventCreate(&slot.end) != cudaSuccess) {
            initialization_failed_ = true;
            std::fprintf(stderr, "FramePrepTimingPool: CUDA event allocation failed\n");
            return false;
        }
    }
    initialized_ = true;
    return true;
}

bool FramePrepTimingPool::begin(uint64_t frame_idx, cudaStream_t stream)
{
    std::lock_guard<std::mutex> guard(mutex_);
    if (!initialize_locked()) {
        throw std::runtime_error(
            "FramePrepTimingPool: cannot initialize CUDA timing events; refusing measured run");
    }
    for (auto& slot : slots_) {
        if (slot.state != State::kFree) continue;
        if (cudaEventRecord(slot.begin, stream) != cudaSuccess) return false;
        slot.frame_idx = frame_idx;
        slot.state = State::kStarted;
        return true;
    }
    return false;
}

bool FramePrepTimingPool::end(uint64_t frame_idx, cudaStream_t stream)
{
    std::lock_guard<std::mutex> guard(mutex_);
    for (auto& slot : slots_) {
        if (slot.state != State::kStarted || slot.frame_idx != frame_idx) continue;
        if (cudaEventRecord(slot.end, stream) != cudaSuccess) {
            slot.state = State::kFree;
            return false;
        }
        slot.state = State::kEnded;
        return true;
    }
    return false;
}

bool FramePrepTimingPool::consume(uint64_t frame_idx, int64_t& elapsed_ns)
{
    std::lock_guard<std::mutex> guard(mutex_);
    for (auto& slot : slots_) {
        if (slot.state != State::kEnded || slot.frame_idx != frame_idx) continue;
        float elapsed_ms = 0.0F;
        const cudaError_t result = cudaEventElapsedTime(&elapsed_ms, slot.begin, slot.end);
        slot.state = State::kFree;
        if (result != cudaSuccess || !std::isfinite(elapsed_ms) || elapsed_ms < 0.0F) return false;
        elapsed_ns = static_cast<int64_t>(std::llround(elapsed_ms * 1000000.0));
        return true;
    }
    return false;
}

void FramePrepTimingPool::cancel(uint64_t frame_idx)
{
    std::lock_guard<std::mutex> guard(mutex_);
    for (auto& slot : slots_) {
        if (slot.state != State::kFree && slot.frame_idx == frame_idx) {
            slot.state = State::kFree;
            return;
        }
    }
}

} // namespace determinism_lab
