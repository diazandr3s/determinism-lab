/*
 * Host timestamp contract shared by capture and measurement operators.
 *
 * CLOCK_REALTIME is retained only as the wire anchor because t0/tm from an HSB are PTP epoch
 * values. Every host-only duration is measured with CLOCK_MONOTONIC, then tf/t2 are projected
 * onto t1's realtime anchor so the existing wire arithmetic remains valid across wall-clock
 * corrections.
 */
#ifndef DETERMINISM_LAB_COMMON_TIMESTAMP_CONTRACT_HPP
#define DETERMINISM_LAB_COMMON_TIMESTAMP_CONTRACT_HPP

#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <time.h>

namespace determinism_lab {

inline constexpr int64_t kNanosecondsPerSecond = 1000000000LL;

inline constexpr const char* kTimestampContract = "determinism-lab/timestamps/v1";
inline constexpr const char* kArrivalMonotonicMetadata = "received_monotonic_ns";
inline constexpr const char* kPreparedMonotonicMetadata = "prepared_monotonic_ns";
inline constexpr const char* kSyntheticT0MonotonicMetadata = "synthetic_t0_monotonic_ns";
inline constexpr const char* kSyntheticTmMonotonicMetadata = "synthetic_tm_monotonic_ns";

inline int64_t read_clock_ns(clockid_t clock_id, const char* label)
{
    struct timespec value {};
    if (clock_gettime(clock_id, &value) != 0 || value.tv_sec < 0 || value.tv_nsec < 0
        || value.tv_nsec >= kNanosecondsPerSecond
        || static_cast<uint64_t>(value.tv_sec)
            > static_cast<uint64_t>(std::numeric_limits<int64_t>::max()
                / kNanosecondsPerSecond)) {
        throw std::runtime_error(std::string(label) + ": could not read a valid clock value");
    }
    return static_cast<int64_t>(value.tv_sec) * kNanosecondsPerSecond
        + static_cast<int64_t>(value.tv_nsec);
}

/*
 * Project `monotonic_value_ns` onto a realtime/monotonic anchor pair without signed overflow.
 * Values on either side of the anchor are supported: synthetic t0 precedes t1, while tf/t2
 * follow it. Returns false rather than saturating or wrapping an invalid measurement.
 */
inline bool project_monotonic_to_realtime(int64_t realtime_anchor_ns,
    int64_t monotonic_anchor_ns, int64_t monotonic_value_ns, int64_t& projected_ns) noexcept
{
    if (realtime_anchor_ns <= 0 || monotonic_anchor_ns <= 0 || monotonic_value_ns <= 0) {
        return false;
    }
    if (monotonic_value_ns >= monotonic_anchor_ns) {
        const int64_t delta = monotonic_value_ns - monotonic_anchor_ns;
        if (realtime_anchor_ns > std::numeric_limits<int64_t>::max() - delta) {
            return false;
        }
        projected_ns = realtime_anchor_ns + delta;
        return true;
    }
    const int64_t delta = monotonic_anchor_ns - monotonic_value_ns;
    if (realtime_anchor_ns <= delta) {
        return false;
    }
    projected_ns = realtime_anchor_ns - delta;
    return true;
}

inline void set_epoch_parts(int64_t epoch_ns, int64_t& seconds, int64_t& nanoseconds)
{
    if (epoch_ns <= 0) {
        throw std::invalid_argument("timestamp projection is not a positive epoch value");
    }
    seconds = epoch_ns / kNanosecondsPerSecond;
    nanoseconds = epoch_ns % kNanosecondsPerSecond;
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_TIMESTAMP_CONTRACT_HPP
