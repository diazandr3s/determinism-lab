/*
 * Small, host-runnable contracts for configuration that is effective only at launch time.
 *
 * Keep these checks independent of Holoscan/CUDA so both native applications, their option
 * preflight, and the repository's host-side contract tests use exactly the same rules.
 */
#ifndef DETERMINISM_LAB_COMMON_RUNTIME_PROVENANCE_HPP
#define DETERMINISM_LAB_COMMON_RUNTIME_PROVENANCE_HPP

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <stdexcept>
#include <string>

#include <sys/stat.h>

namespace determinism_lab {

// The controller accepts the short alphanumeric V4L2 representation emitted by v4l2-ctl. Keep
// the native boundary equally strict so an invalid requested format never reaches graph setup or
// appears in an effective sidecar.
inline bool valid_v4l2_fourcc(const std::string& value)
{
    return !value.empty() && value.size() <= 4
        && std::all_of(value.begin(), value.end(), [](unsigned char c) {
               return std::isalnum(c) != 0;
           });
}

/*
 * Validate the requested/effective CUDA MPS claim.
 *
 * The launcher proves the repository-owned daemon identity before it starts the application.
 * Native code independently proves that an effective MPS launch sees the mounted pipe and live
 * control endpoint. `validate_only` describes the post-preflight launch plan, so it validates the
 * requested/effective agreement without requiring the daemon to have been started yet.
 */
inline void validate_cuda_mps_runtime(
    bool requested, bool active, bool validate_only)
{
    if (requested != active) {
        throw std::runtime_error(
            "CUDA MPS requested/effective state differs; refusing ambiguous provenance");
    }
    if (validate_only) {
        return;
    }

    const char* pipe_env = std::getenv("CUDA_MPS_PIPE_DIRECTORY");
    const bool pipe_configured = pipe_env != nullptr && pipe_env[0] != '\0';
    if (!active) {
        if (pipe_configured) {
            throw std::runtime_error(
                "CUDA MPS is marked inactive but CUDA_MPS_PIPE_DIRECTORY is set");
        }
        return;
    }
    if (!pipe_configured) {
        throw std::runtime_error(
            "CUDA MPS is marked active but CUDA_MPS_PIPE_DIRECTORY is not set");
    }

    std::string control_path(pipe_env);
    if (control_path.back() != '/') {
        control_path.push_back('/');
    }
    control_path += "control";
    struct stat control_stat {};
    if (stat(control_path.c_str(), &control_stat) != 0) {
        throw std::runtime_error(
            "CUDA MPS is marked active but its control endpoint is unavailable");
    }
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_RUNTIME_PROVENANCE_HPP
