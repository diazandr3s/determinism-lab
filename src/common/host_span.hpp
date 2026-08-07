/*
 * Determinism Lab generic host-span record-file ABI.
 *
 * This contract is deliberately independent of Holoscan and of MetricsRecord.  It lets an
 * application publish bounded, same-process CLOCK_MONOTONIC/steady_clock spans without adopting
 * the standard application's source-specific timestamp layout.  The Python mirror and strict
 * reader live in labctl/host_span.py.
 *
 * A file starts with one 64-byte HostSpanHeader followed by fixed 48-byte HostSpanRecord values.
 * The initial header is INCOMPLETE and carries an impossible record count.  finalize() flushes
 * the payload and rewrites a COMPLETE header with the exact count and payload CRC32.  Therefore a
 * crash, a forgotten finalize(), truncation, concatenation, or an aligned partial write cannot be
 * mistaken for completed evidence.
 */

#ifndef DETERMINISM_LAB_COMMON_HOST_SPAN_HPP
#define DETERMINISM_LAB_COMMON_HOST_SPAN_HPP

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <string>
#include <thread>

namespace determinism_lab::host_span {

inline constexpr char kSchema[] = "determinism-lab/host-span/v1";
inline constexpr std::uint8_t kMagic[8] = {'D', 'L', 'H', 'S', 'P', 'A', 'N', '1'};
inline constexpr std::uint16_t kVersion = 1;
inline constexpr std::uint8_t kClockHostMonotonic = 1;
inline constexpr std::uint8_t kStateIncomplete = 0;
inline constexpr std::uint8_t kStateComplete = 1;
inline constexpr std::uint64_t kHardMaxRecords = 10'000'000;
inline constexpr std::uint64_t kIncompleteRecordCount =
    std::numeric_limits<std::uint64_t>::max();
inline constexpr std::uint64_t kInvalidSampleId = std::numeric_limits<std::uint64_t>::max();

enum class Status : std::uint16_t {
    kValid = 1,
    kInvalid = 2,
    kDropped = 3,
};

// These portable reasons cover the expected phase-1 failures.  Applications may reserve a
// non-zero application-specific code in their reviewed instrumentation plan; zero always means
// "no failure" and is legal only for kValid records.
enum class Reason : std::uint32_t {
    kUnspecified = 1,
    kEndpointInvalid = 2,
    kCorrelationMissing = 3,
    kClockFailure = 4,
    kUpstreamDrop = 5,
    kInstrumentationDrop = 6,
};

#pragma pack(push, 1)
struct HostSpanHeader {
    std::uint8_t magic[8];
    std::uint16_t version;
    std::uint16_t header_size;
    std::uint16_t record_size;
    std::uint8_t clock;
    std::uint8_t state;
    std::uint64_t max_records;
    std::uint64_t record_count;
    std::uint32_t payload_crc32;
    std::uint8_t reserved[28];
};

struct HostSpanRecord {
    std::uint64_t sequence;
    std::uint64_t sample_id;
    std::uint32_t span_id;
    std::uint16_t status;
    std::uint16_t flags;
    std::uint64_t start_ns;
    std::uint64_t end_ns;
    std::uint32_t reason;
    std::uint32_t reserved;
};
#pragma pack(pop)

static_assert(sizeof(HostSpanHeader) == 64, "HostSpanHeader must be 64 bytes");
static_assert(sizeof(HostSpanRecord) == 48, "HostSpanRecord must be 48 bytes");
static_assert(std::chrono::steady_clock::is_steady,
    "host-span/v1 requires a monotonic std::chrono::steady_clock");

inline std::uint64_t monotonic_now_ns()
{
    const auto value = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now().time_since_epoch())
                           .count();
    if (value <= 0) {
        throw std::runtime_error("host-span/v1 monotonic clock returned a non-positive value");
    }
    return static_cast<std::uint64_t>(value);
}

namespace detail {

inline bool native_little_endian()
{
    constexpr std::uint16_t marker = 1;
    return *reinterpret_cast<const std::uint8_t*>(&marker) == 1;
}

inline std::uint32_t crc32_update(
    std::uint32_t state, const std::uint8_t* bytes, std::size_t size)
{
    for (std::size_t index = 0; index < size; ++index) {
        state ^= bytes[index];
        for (unsigned bit = 0; bit < 8; ++bit) {
            const std::uint32_t mask = 0u - (state & 1u);
            state = (state >> 1u) ^ (0xEDB88320u & mask);
        }
    }
    return state;
}

} // namespace detail

class Recorder {
public:
    // Create a new file without replacing an existing artifact.  The C11 "x" mode is supported
    // by the C runtimes used on Linux, macOS, and supported Windows toolchains; refusing an
    // unavailable/existing path is safer than silently falling back to truncation.
    explicit Recorder(const std::string& path, std::uint64_t max_records)
        : owner_(std::this_thread::get_id())
        , max_records_(max_records)
    {
        if (!detail::native_little_endian()) {
            throw std::runtime_error("host-span/v1 requires a little-endian host");
        }
        if (max_records == 0 || max_records > kHardMaxRecords) {
            throw std::invalid_argument(
                "host-span/v1 max_records must be between 1 and 10000000");
        }
        file_ = std::fopen(path.c_str(), "wbx");
        if (file_ == nullptr) {
            throw std::runtime_error(
                "host-span/v1 cannot create output file (it may already exist): " + path);
        }
        const HostSpanHeader header = make_header(
            kStateIncomplete, kIncompleteRecordCount, 0);
        if (std::fwrite(&header, sizeof(header), 1, file_) != 1 || std::fflush(file_) != 0) {
            failed_.store(true, std::memory_order_release);
            std::fclose(file_);
            file_ = nullptr;
            throw std::runtime_error("host-span/v1 could not write its incomplete header");
        }
    }

    Recorder(const Recorder&) = delete;
    Recorder& operator=(const Recorder&) = delete;
    Recorder(Recorder&&) = delete;
    Recorder& operator=(Recorder&&) = delete;

    ~Recorder() noexcept { abort(); }

    void record(std::uint64_t sample_id, std::uint32_t span_id,
        std::uint64_t start_ns, std::uint64_t end_ns)
    {
        if (start_ns == 0 || end_ns < start_ns) {
            fail_invalid("valid host span requires non-zero ordered timestamps");
        }
        write(sample_id, span_id, Status::kValid, start_ns, end_ns, 0);
    }

    void record_invalid(std::uint64_t sample_id, std::uint32_t span_id, Reason reason)
    {
        record_invalid(sample_id, span_id, static_cast<std::uint32_t>(reason));
    }

    void record_invalid(std::uint64_t sample_id, std::uint32_t span_id, std::uint32_t reason)
    {
        if (reason == 0) {
            fail_invalid("invalid host span requires a non-zero reason");
        }
        write(sample_id, span_id, Status::kInvalid, 0, 0, reason);
    }

    void record_dropped(std::uint64_t sample_id, std::uint32_t span_id, Reason reason)
    {
        record_dropped(sample_id, span_id, static_cast<std::uint32_t>(reason));
    }

    void record_dropped(std::uint64_t sample_id, std::uint32_t span_id, std::uint32_t reason)
    {
        if (reason == 0) {
            fail_invalid("dropped host span requires a non-zero reason");
        }
        write(sample_id, span_id, Status::kDropped, 0, 0, reason);
    }

    std::uint64_t record_count() const noexcept { return record_count_; }
    std::uint64_t max_records() const noexcept { return max_records_; }

    void finalize()
    {
        require_owner();
        if (file_ == nullptr) {
            throw std::logic_error("host-span/v1 recorder is already closed");
        }
        if (failed_.load(std::memory_order_acquire)) {
            abort();
            throw std::runtime_error(
                "host-span/v1 recorder previously failed; artifact remains incomplete");
        }
        if (std::fflush(file_) != 0) {
            fail_io("host-span/v1 could not flush its record payload");
        }
        const HostSpanHeader header = make_header(
            kStateComplete, record_count_, crc_state_ ^ 0xFFFFFFFFu);
        if (std::fseek(file_, 0, SEEK_SET) != 0
            || std::fwrite(&header, sizeof(header), 1, file_) != 1
            || std::fflush(file_) != 0) {
            fail_io("host-span/v1 could not commit its complete header");
        }
        std::FILE* completed = file_;
        file_ = nullptr;
        if (std::fclose(completed) != 0) {
            failed_.store(true, std::memory_order_release);
            throw std::runtime_error("host-span/v1 could not close its completed artifact");
        }
        finalized_ = true;
    }

    // Close without publishing a COMPLETE header.  Strict readers will reject the artifact.
    void abort() noexcept
    {
        if (file_ != nullptr) {
            std::fclose(file_);
            file_ = nullptr;
        }
    }

    bool finalized() const noexcept { return finalized_; }

private:
    HostSpanHeader make_header(
        std::uint8_t state, std::uint64_t count, std::uint32_t payload_crc32) const
    {
        HostSpanHeader header {};
        std::memcpy(header.magic, kMagic, sizeof(kMagic));
        header.version = kVersion;
        header.header_size = sizeof(HostSpanHeader);
        header.record_size = sizeof(HostSpanRecord);
        header.clock = kClockHostMonotonic;
        header.state = state;
        header.max_records = max_records_;
        header.record_count = count;
        header.payload_crc32 = payload_crc32;
        return header;
    }

    [[noreturn]] void fail_invalid(const char* message)
    {
        failed_.store(true, std::memory_order_release);
        throw std::invalid_argument(message);
    }

    [[noreturn]] void fail_io(const char* message)
    {
        failed_.store(true, std::memory_order_release);
        abort();
        throw std::runtime_error(message);
    }

    void require_owner()
    {
        if (owner_ != std::this_thread::get_id()) {
            failed_.store(true, std::memory_order_release);
            throw std::logic_error(
                "host-span/v1 recorder must be used by exactly one producer thread");
        }
    }

    void write(std::uint64_t sample_id, std::uint32_t span_id, Status status,
        std::uint64_t start_ns, std::uint64_t end_ns, std::uint32_t reason)
    {
        require_owner();
        if (file_ == nullptr || finalized_) {
            fail_invalid("host-span/v1 recorder is closed");
        }
        if (failed_.load(std::memory_order_acquire)) {
            throw std::runtime_error("host-span/v1 recorder previously failed");
        }
        if (sample_id == kInvalidSampleId) {
            fail_invalid("host-span/v1 sample_id uses the invalid uint64 sentinel");
        }
        if (span_id == 0) {
            fail_invalid("host-span/v1 span_id must be a positive uint32");
        }
        if (record_count_ >= max_records_) {
            fail_invalid("host-span/v1 max_records capacity exceeded");
        }
        HostSpanRecord record {};
        record.sequence = record_count_;
        record.sample_id = sample_id;
        record.span_id = span_id;
        record.status = static_cast<std::uint16_t>(status);
        record.start_ns = start_ns;
        record.end_ns = end_ns;
        record.reason = reason;
        if (std::fwrite(&record, sizeof(record), 1, file_) != 1) {
            fail_io("host-span/v1 record write failed");
        }
        crc_state_ = detail::crc32_update(crc_state_,
            reinterpret_cast<const std::uint8_t*>(&record), sizeof(record));
        ++record_count_;
    }

    std::thread::id owner_;
    std::FILE* file_ = nullptr;
    std::uint64_t max_records_ = 0;
    std::uint64_t record_count_ = 0;
    std::uint32_t crc_state_ = 0xFFFFFFFFu;
    std::atomic<bool> failed_ {false};
    bool finalized_ = false;
};

} // namespace determinism_lab::host_span

#endif // DETERMINISM_LAB_COMMON_HOST_SPAN_HPP
