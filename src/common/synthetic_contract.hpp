/*
 * Pure, host-testable parts of the synthetic transport contract.
 *
 * The operator and the run sidecar both need the effective chunk size. Keeping the resolution in
 * one dependency-free header prevents the manifest from reporting the request while UDP silently
 * uses its protocol ceiling.
 */
#ifndef DETERMINISM_LAB_COMMON_SYNTHETIC_CONTRACT_HPP
#define DETERMINISM_LAB_COMMON_SYNTHETIC_CONTRACT_HPP

#include <algorithm>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>

namespace determinism_lab {

constexpr int64_t kSimMaxUdpPayload = 65507;
constexpr int64_t kSimPacketHeaderBytes = 40;
// UcxxReceiverOp's buffer_size is an int in the distributed topology. Keep one geometry contract
// across both applications instead of letting the single app accept a frame the distributed app
// later truncates through a 32-bit buffer parameter.
constexpr int64_t kMaxSyntheticFrameBytes = std::numeric_limits<int32_t>::max();

struct SyntheticGeometry {
    int width;
    int height;
    int64_t frame_bytes;
};

inline SyntheticGeometry resolve_synthetic_geometry(int width, int height, int64_t requested_bytes)
{
    if (width <= 0 || height <= 0 || requested_bytes < 0) {
        throw std::invalid_argument("synthetic geometry and payload must be positive");
    }
    const int64_t row_bytes = static_cast<int64_t>(width) * 4;
    if (requested_bytes > 0) {
        const int64_t rows = requested_bytes / row_bytes
            + (requested_bytes % row_bytes == 0 ? 0 : 1);
        if (rows <= 0 || rows > std::numeric_limits<int>::max()) {
            throw std::invalid_argument("synthetic payload resolves to an unsupported height");
        }
        height = static_cast<int>(rows);
    }
    if (row_bytes > kMaxSyntheticFrameBytes / height) {
        throw std::invalid_argument(
            "synthetic frame exceeds the 32-bit distributed transport limit");
    }
    return { width, height, row_bytes * height };
}

inline int64_t effective_sim_chunk_bytes(
    const std::string& transport, int64_t frame_bytes, int64_t requested)
{
    if (transport != "udp" && transport != "tcp") {
        return 0; // chunking is not part of the memory/pcie paths
    }
    int64_t effective = (requested <= 0 || requested >= frame_bytes) ? frame_bytes : requested;
    if (transport == "udp") {
        effective = std::min(effective, kSimMaxUdpPayload - kSimPacketHeaderBytes);
    }
    return effective;
}

inline uint32_t sim_chunk_count(int64_t frame_bytes, int64_t chunk_bytes)
{
    if (frame_bytes <= 0 || chunk_bytes <= 0) {
        throw std::invalid_argument("synthetic frame/chunk sizes must be positive");
    }
    const int64_t count = frame_bytes / chunk_bytes
        + (frame_bytes % chunk_bytes == 0 ? 0 : 1);
    if (count > std::numeric_limits<uint32_t>::max()) {
        throw std::invalid_argument("synthetic frame has too many chunks");
    }
    return static_cast<uint32_t>(count);
}

// Dependency-free validation for the untrusted fields shared by UDP datagrams and TCP chunk
// headers. Exact payload sizing ensures that a short middle chunk cannot leave stale bytes in the
// output frame while still reaching the advertised chunk count.
inline bool valid_sim_packet_fields(int64_t frame_bytes, int64_t chunk_bytes,
    uint32_t chunk_index, uint32_t chunk_count, uint32_t payload_bytes,
    int64_t t0_ns, int64_t tm_ns)
{
    if (frame_bytes <= 0 || chunk_bytes <= 0) {
        return false;
    }
    const int64_t count = frame_bytes / chunk_bytes
        + (frame_bytes % chunk_bytes == 0 ? 0 : 1);
    if (count <= 0 || count > std::numeric_limits<uint32_t>::max()) {
        return false;
    }
    const uint32_t expected_count = static_cast<uint32_t>(count);
    if (chunk_count != expected_count || chunk_index >= expected_count
        || t0_ns <= 0 || tm_ns < t0_ns) {
        return false;
    }
    const int64_t offset = static_cast<int64_t>(chunk_index) * chunk_bytes;
    const uint32_t expected_payload = static_cast<uint32_t>(
        std::min<int64_t>(chunk_bytes, frame_bytes - offset));
    return payload_bytes == expected_payload;
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_SYNTHETIC_CONTRACT_HPP
