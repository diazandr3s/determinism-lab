/* Shared statistical conventions for native diagnostic output. */

#ifndef DETERMINISM_LAB_COMMON_STATISTICS_HPP
#define DETERMINISM_LAB_COMMON_STATISTICS_HPP

#include <cstddef>
#include <stdexcept>

namespace determinism_lab {

// Conventional nearest-rank percentile: rank=ceil(percentile*count/100), then convert to a
// zero-based index. Every returned percentile is an observed sample, matching dashboard/exports.
constexpr size_t nearest_rank_index(size_t count, size_t percentile)
{
    if (count == 0 || percentile == 0 || percentile > 100) {
        throw std::invalid_argument("nearest-rank requires samples and a percentile in 1..100");
    }
    return (count * percentile - 1) / 100;
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_STATISTICS_HPP
