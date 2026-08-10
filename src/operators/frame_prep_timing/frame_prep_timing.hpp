/*
 * Non-blocking CUDA-event measurement for completed frame preparation.
 *
 * ArrivalStampOp records the start event immediately after the repository-owned receiver
 * boundary. PrepStampOp records the end event after the final preparation dependency. Neither
 * operation synchronizes. InstrumentationOp consumes the elapsed time only after its existing
 * result-stream synchronization has made the event pair complete.
 */
#ifndef DETERMINISM_LAB_OPERATORS_FRAME_PREP_TIMING_HPP
#define DETERMINISM_LAB_OPERATORS_FRAME_PREP_TIMING_HPP

#include <array>
#include <cstdint>
#include <mutex>

#include <cuda_runtime.h>
#include <holoscan/holoscan.hpp>

namespace determinism_lab {

class FramePrepTimingPool : public holoscan::Resource {
public:
    HOLOSCAN_RESOURCE_FORWARD_ARGS(FramePrepTimingPool)
    FramePrepTimingPool() = default;
    ~FramePrepTimingPool() override;

    bool begin(uint64_t frame_idx, cudaStream_t stream);
    bool end(uint64_t frame_idx, cudaStream_t stream);
    bool consume(uint64_t frame_idx, int64_t& elapsed_ns);
    void cancel(uint64_t frame_idx);

private:
    enum class State : uint8_t { kFree, kStarted, kEnded };
    struct Slot {
        cudaEvent_t begin = nullptr;
        cudaEvent_t end = nullptr;
        uint64_t frame_idx = 0;
        State state = State::kFree;
    };

    static constexpr size_t kCapacity = 128;
    bool initialize_locked();

    std::array<Slot, kCapacity> slots_ {};
    bool initialized_ = false;
    bool initialization_failed_ = false;
    std::mutex mutex_;
};

} // namespace determinism_lab
#endif
