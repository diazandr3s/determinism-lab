/* Strict numeric parsing for machine-generated benchmark command lines. */
#ifndef DETERMINISM_LAB_COMMON_PARSE_NUMBER_HPP
#define DETERMINISM_LAB_COMMON_PARSE_NUMBER_HPP

#include <cctype>
#include <cmath>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>

namespace determinism_lab {

inline void reject_non_numeric_spacing(const std::string& value)
{
    if (value.empty()) {
        throw std::invalid_argument("empty numeric value");
    }
    for (const unsigned char c : value) {
        if (std::isspace(c) != 0) {
            throw std::invalid_argument("whitespace in numeric value");
        }
    }
}

inline int64_t parse_int64_exact(const std::string& value)
{
    reject_non_numeric_spacing(value);
    size_t end = 0;
    const long long parsed = std::stoll(value, &end, 10);
    if (end != value.size()) {
        throw std::invalid_argument("trailing characters in integer value");
    }
    return static_cast<int64_t>(parsed);
}

inline int parse_int_exact(const std::string& value)
{
    const int64_t parsed = parse_int64_exact(value);
    if (parsed < std::numeric_limits<int>::min() || parsed > std::numeric_limits<int>::max()) {
        throw std::out_of_range("integer value does not fit int");
    }
    return static_cast<int>(parsed);
}

inline uint64_t parse_uint64_exact(const std::string& value)
{
    reject_non_numeric_spacing(value);
    if (value.front() == '-') {
        throw std::invalid_argument("negative unsigned integer value");
    }
    size_t end = 0;
    const unsigned long long parsed = std::stoull(value, &end, 10);
    if (end != value.size()) {
        throw std::invalid_argument("trailing characters in unsigned integer value");
    }
    return static_cast<uint64_t>(parsed);
}

inline double parse_double_exact(const std::string& value)
{
    reject_non_numeric_spacing(value);
    size_t end = 0;
    const double parsed = std::stod(value, &end);
    if (end != value.size() || !std::isfinite(parsed)) {
        throw std::invalid_argument("invalid finite floating-point value");
    }
    return parsed;
}

inline float parse_float_exact(const std::string& value)
{
    const double parsed = parse_double_exact(value);
    if (parsed < -std::numeric_limits<float>::max()
        || parsed > std::numeric_limits<float>::max()) {
        throw std::out_of_range("floating-point value does not fit float");
    }
    return static_cast<float>(parsed);
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_PARSE_NUMBER_HPP
