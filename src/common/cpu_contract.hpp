/* Host-testable CPU placement contract for K1/K2. */
#ifndef DETERMINISM_LAB_COMMON_CPU_CONTRACT_HPP
#define DETERMINISM_LAB_COMMON_CPU_CONTRACT_HPP

#include <algorithm>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace determinism_lab {

using CpuRole = std::pair<std::string, int>;

inline void validate_cpu_roles_against_online_ids(
    const std::vector<CpuRole>& roles, const std::vector<int>& available)
{
    for (size_t i = 0; i < roles.size(); ++i) {
        const auto& [name, core] = roles[i];
        if (core < 0 || std::find(available.begin(), available.end(), core) == available.end()) {
            throw std::runtime_error("K1/K2: " + name + " core " + std::to_string(core)
                + " is not online and available to this process");
        }
        for (size_t j = 0; j < i; ++j) {
            if (roles[j].second == core && roles[j].first != name) {
                throw std::runtime_error("runtime scheduling: " + name + " and "
                    + roles[j].first + " roles must use disjoint CPU sets");
            }
        }
    }
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_CPU_CONTRACT_HPP
