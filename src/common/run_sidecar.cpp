#include "common/run_sidecar.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <random>
#include <sstream>
#include <stdexcept>

#include <unistd.h>

#include "common/metrics_wire.hpp"
#include "common/runtime_provenance.hpp"
#include "common/timestamp_contract.hpp"

namespace determinism_lab {

namespace {

bool valid_sha256(const std::string& value)
{
    return value.size() == 64
        && std::all_of(value.begin(), value.end(),
            [](unsigned char c) { return std::isxdigit(c) != 0; });
}

bool valid_lower_sha256(const std::string& value)
{
    return value.size() == 64
        && std::all_of(value.begin(), value.end(), [](unsigned char c) {
            return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        });
}

bool valid_git_revision(const std::string& value)
{
    return value.size() == 40
        && std::all_of(value.begin(), value.end(),
            [](unsigned char c) { return std::isxdigit(c) != 0; });
}

bool valid_image_digest(const std::string& value)
{
    return value.rfind("sha256:", 0) == 0 && valid_sha256(value.substr(7));
}

bool valid_ai_model(const std::string& value)
{
    return value == "DA3-SMALL" || value == "DA3-BASE";
}

bool valid_source_manifest(const RunDescription& run)
{
    if (run.source == static_cast<int64_t>(Source::kUsb)) {
        return run.effective_source == "v4l2" && run.transport == "v4l2"
            && run.sim_transport.empty();
    }
    if (run.source == static_cast<int64_t>(Source::kSim)) {
        const bool valid_sim_transport = run.sim_transport == "memory"
            || run.sim_transport == "pcie" || run.sim_transport == "udp"
            || run.sim_transport == "tcp";
        return run.effective_source == "sim" && run.transport == "sim" && valid_sim_transport;
    }
    const bool valid_hsb = run.effective_source == "hsb" && run.sim_transport.empty();
    if (run.source == static_cast<int64_t>(Source::kLinux)) {
        return valid_hsb && run.transport == "sockets";
    }
    if (run.source == static_cast<int64_t>(Source::kCoe)) {
        return valid_hsb && run.transport == "coe";
    }
    if (run.source == static_cast<int64_t>(Source::kRoce)) {
        return valid_hsb && run.transport == "roce";
    }
    return false;
}

bool valid_gpu_uuid(const std::string& value)
{
    if (value.size() != 40 || value.rfind("GPU-", 0) != 0) {
        return false;
    }
    for (size_t i = 4; i < value.size(); ++i) {
        const bool hyphen = i == 12 || i == 17 || i == 22 || i == 27;
        if ((hyphen && value[i] != '-')
            || (!hyphen && std::isxdigit(static_cast<unsigned char>(value[i])) == 0)) {
            return false;
        }
    }
    return true;
}

bool valid_device_uuid(const std::string& value)
{
    if (value.size() == 32) {
        return std::all_of(value.begin(), value.end(),
            [](unsigned char c) { return std::isxdigit(c) != 0; });
    }
    if (value.size() != 36) {
        return false;
    }
    for (size_t i = 0; i < value.size(); ++i) {
        const bool hyphen = i == 8 || i == 13 || i == 18 || i == 23;
        if ((hyphen && value[i] != '-')
            || (!hyphen && std::isxdigit(static_cast<unsigned char>(value[i])) == 0)) {
            return false;
        }
    }
    return true;
}

std::string json_escape(const std::string& value)
{
    std::ostringstream out;
    for (const unsigned char c : value) {
        switch (c) {
        case '"': out << "\\\""; break;
        case '\\': out << "\\\\"; break;
        case '\b': out << "\\b"; break;
        case '\f': out << "\\f"; break;
        case '\n': out << "\\n"; break;
        case '\r': out << "\\r"; break;
        case '\t': out << "\\t"; break;
        default:
            if (c < 0x20) {
                out << "\\u" << std::hex << std::setw(4) << std::setfill('0')
                    << static_cast<unsigned int>(c) << std::dec;
            } else {
                out << static_cast<char>(c);
            }
        }
    }
    return out.str();
}

std::string uuid_v4()
{
    std::array<unsigned char, 16> bytes {};
    std::random_device random;
    for (auto& byte : bytes) {
        byte = static_cast<unsigned char>(random());
    }
    bytes[6] = static_cast<unsigned char>((bytes[6] & 0x0fU) | 0x40U);
    bytes[8] = static_cast<unsigned char>((bytes[8] & 0x3fU) | 0x80U);

    std::ostringstream out;
    out << std::hex << std::setfill('0');
    for (size_t i = 0; i < bytes.size(); ++i) {
        if (i == 4 || i == 6 || i == 8 || i == 10) {
            out << '-';
        }
        out << std::setw(2) << static_cast<unsigned int>(bytes[i]);
    }
    return out.str();
}

void string_field(std::ostringstream& json, const char* name, const std::string& value)
{
    json << "\"" << name << "\":\"" << json_escape(value) << "\",";
}

struct TimestampSemantics {
    const char* t0_clock;
    const char* t0_semantics;
    const char* tm_clock;
    const char* tm_semantics;
};

TimestampSemantics timestamp_semantics(const RunDescription& run)
{
    if (run.effective_source == "hsb") {
        return { "fpga_ptp", "hsb_frame_timestamp", "fpga_ptp",
            "hsb_payload_timestamp" };
    }
    if (run.effective_source == "sim") {
        return { "host_realtime_projected", "scheduled_frame_time",
            "host_realtime_projected", "producer_payload_complete" };
    }
    return { "absent", "absent", "absent", "absent" };
}

} // namespace

PreparedRunSidecar prepare_run_sidecar(
    const std::string& metrics_dir, const RunDescription& run)
{
    if (metrics_dir.empty()) {
        return PreparedRunSidecar {};
    }
    if (!valid_device_uuid(run.device_uuid)) {
        throw std::runtime_error(
            "run sidecar: --device-uuid must be a canonical UUID or 32-hex machine-id");
    }
    const bool valid_application = (run.application_id == "critical-path"
        && run.topology == "single" && !run.distributed)
        || (run.application_id == "critical-path-distributed"
            && run.topology == "distributed" && run.distributed);
    const bool effective_load = (run.knobs_effective & kKnobLoad) != 0;
    const bool effective_k3 = (run.knobs_effective & kKnobK3) != 0;
    const bool valid_sm_allocation = effective_k3
        ? run.critical_sms > 0 && run.load_sms > 0
        : run.critical_sms == 0 && run.load_sms == 0;
    const bool valid_video_format = run.effective_source == "v4l2"
        ? valid_v4l2_fourcc(run.video_format)
        : run.video_format.empty();
    const bool valid_v4l2_endpoint = run.effective_source == "v4l2"
        ? valid_lower_sha256(run.v4l2_endpoint_fingerprint_sha256)
        : run.v4l2_endpoint_fingerprint_sha256.empty();
    if (!valid_application || !valid_source_manifest(run)
        || run.host_id <= 0 || run.host_id > 255
        || run.gpu_target < 1 || run.gpu_target > 2
        || run.width <= 0 || run.height <= 0 || !std::isfinite(run.fps) || run.fps <= 0.0
        || !std::isfinite(run.deadline_ms) || run.deadline_ms <= 0.0
        || !valid_image_digest(run.image_id) || !valid_sha256(run.binary_sha256)
        || !valid_git_revision(run.git_revision)
        || !valid_sha256(run.deployment_manifest_sha256)
        || !valid_gpu_uuid(run.gpu_uuid) || run.gpu_name.empty()
        || run.cuda_driver_version <= 0 || run.kernel_release.empty()
        || run.kernel_release == "unknown"
        || run.knobs != run.knobs_effective || run.load != effective_load
        || !valid_sm_allocation || !valid_video_format || !valid_v4l2_endpoint
        || run.cuda_mps_requested != run.cuda_mps_active
        || (run.cuda_mps_active
            && run.gpu_target != static_cast<int64_t>(GpuTarget::kDgpu))
        || (run.knobs_effective & kKnobK4) != 0 || (run.show_depth && !run.load)
        || (run.effective_source == "hsb"
            && (!run.ptp_locked
                || run.ptp_offset_ns <= -10000 || run.ptp_offset_ns >= 10000))
        || (run.effective_source != "hsb"
            && (run.ptp_locked || run.ptp_warm_start || run.ptp_offset_ns != 0))
        || (run.load
            && (run.engine_path.empty() || !valid_sha256(run.engine_sha256)
                || !valid_ai_model(run.ai_model)))
        || (!run.load
            && (!run.engine_path.empty() || !run.engine_sha256.empty()
                || !run.ai_model.empty()))) {
        throw std::runtime_error(
            "run sidecar: effective manifest is incomplete or internally inconsistent");
    }

    // Nanosecond time + process id + UUID prevents collisions between simultaneous roles and fast
    // restarts. The UUID is the stable identity; the timestamp remains for human sorting.
    const auto now = std::chrono::system_clock::now();
    const int64_t now_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
        now.time_since_epoch()).count();
    const std::time_t now_t = std::chrono::system_clock::to_time_t(now);
    std::tm tm_buf {};
    gmtime_r(&now_t, &tm_buf);
    char stamp[32];
    std::strftime(stamp, sizeof(stamp), "%Y%m%dT%H%M%S", &tm_buf);
    const std::string run_uuid = uuid_v4();
    const TimestampSemantics clocks = timestamp_semantics(run);

    std::ostringstream id;
    id << "run_" << stamp << '_' << std::setw(9) << std::setfill('0')
       << (now_ns % 1000000000LL) << '_' << getpid() << '_' << run_uuid << "_host" << run.host_id;
    const std::string run_id = id.str();
    const std::string metrics_file = metrics_dir + "/" + run_id + ".bin";
    const std::string sidecar = metrics_dir + "/" + run_id + ".json";

    std::ostringstream json;
    json << '{';
    // Sidecar v1 is an additive JSON manifest: readers ignore unknown keys and may classify a v1
    // artifact missing newly required effective fields as legacy/non-comparable. These provenance
    // axes do not change record bytes or reinterpret an existing field, so they deliberately do
    // not bump either the sidecar schema or the metrics wire version.
    json << "\"schema_version\":1,";
    string_field(json, "run_id", run_id);
    string_field(json, "run_uuid", run_uuid);
    string_field(json, "application_id", run.application_id);
    json << "\"start_unix_s\":" << static_cast<long long>(now_t) << ',';
    json << "\"start_unix_ns\":" << now_ns << ',';
    json << "\"host_id\":" << run.host_id << ',';
    string_field(json, "device_uuid", run.device_uuid);
    json << "\"source\":" << run.source << ',';
    json << "\"gpu_target\":" << run.gpu_target << ',';
    json << "\"knobs\":" << run.knobs << ',';
    json << "\"load\":" << (run.load ? "true" : "false") << ',';
    json << "\"show_camera\":" << (run.show_camera ? "true" : "false") << ',';
    json << "\"show_depth\":" << (run.show_depth ? "true" : "false") << ',';
    json << "\"camera_mode\":" << run.camera_mode << ',';
    json << "\"frame_limit\":" << run.frame_limit << ',';
    string_field(json, "kernel", run.kernel);
    json << "\"bodies\":" << run.bodies << ',';
    json << "\"ai_input_size\":" << run.ai_input_size << ',';
    json << "\"wire_version\":" << static_cast<int>(kMetricsVersion) << ',';
    json << "\"distributed\":" << (run.distributed ? "true" : "false") << ',';
    string_field(json, "topology", run.topology);
    string_field(json, "requested_source", run.requested_source);
    string_field(json, "effective_source", run.effective_source);
    string_field(json, "transport", run.transport);
    string_field(json, "sim_transport", run.sim_transport);
    string_field(json, "video_format", run.video_format);
    string_field(json, "v4l2_endpoint_fingerprint_sha256",
        run.v4l2_endpoint_fingerprint_sha256);
    string_field(json, "timestamp_contract", kTimestampContract);
    string_field(json, "t0_clock", clocks.t0_clock);
    string_field(json, "t0_semantics", clocks.t0_semantics);
    string_field(json, "tm_clock", clocks.tm_clock);
    string_field(json, "tm_semantics", clocks.tm_semantics);
    string_field(json, "t1_clock", "host_realtime");
    string_field(json, "t1_semantics", "post_receiver_observation");
    string_field(json, "host_duration_clock", "host_monotonic");
    string_field(json, "tf_t2_encoding", "t1_plus_monotonic_delta");
    string_field(json, "ai_duration_clock", "host_monotonic");
    json << "\"width\":" << run.width << ',';
    json << "\"height\":" << run.height << ',';
    json << std::setprecision(12);
    json << "\"fps\":" << run.fps << ',';
    json << "\"deadline_ms\":" << run.deadline_ms << ',';
    json << "\"sim_chunk\":" << run.sim_chunk << ',';
    json << "\"pattern_enabled\":" << (run.pattern_enabled ? "true" : "false") << ',';
    json << "\"pattern\":" << run.pattern << ',';
    json << "\"exposure\":" << run.exposure << ',';
    json << "\"analog_gain\":" << run.analog_gain << ',';
    json << "\"digital_gain\":" << run.digital_gain << ',';
    json << "\"ptp_locked\":" << (run.ptp_locked ? "true" : "false") << ',';
    json << "\"ptp_warm_start\":" << (run.ptp_warm_start ? "true" : "false") << ',';
    json << "\"ptp_offset_ns\":" << run.ptp_offset_ns << ',';
    json << "\"dynamic_input_dims\":" << (run.dynamic_input_dims ? "true" : "false") << ',';
    json << "\"result_sync\":" << (run.result_sync ? "true" : "false") << ',';
    string_field(json, "scheduler", run.scheduler);
    json << "\"workers\":" << run.workers << ',';
    if (!run.scheduling_requested_json.empty()) {
        json << "\"scheduling_requested\":" << run.scheduling_requested_json << ',';
        json << "\"scheduling_effective\":" << run.scheduling_effective_json << ',';
        string_field(json, "runtime_attestation_status", run.runtime_attestation_status);
        json << "\"runtime_attestation_differences\":"
             << run.runtime_attestation_differences_json << ',';
        json << "\"branch_flow_counters\":" << run.branch_flow_counters_json << ',';
        json << "\"os_scheduling_evidence\":" << run.os_scheduling_evidence_json << ',';
    }
    string_field(json, "knobs_requested", run.knobs_requested);
    json << "\"knobs_effective\":" << run.knobs_effective << ',';
    json << "\"critical_sms\":" << run.critical_sms << ',';
    json << "\"load_sms\":" << run.load_sms << ',';
    json << "\"cuda_mps_requested\":"
         << (run.cuda_mps_requested ? "true" : "false") << ',';
    json << "\"cuda_mps_active\":" << (run.cuda_mps_active ? "true" : "false") << ',';
    string_field(json, "engine_path", run.engine_path);
    string_field(json, "engine_sha256", run.engine_sha256);
    string_field(json, "ai_model", run.ai_model);
    string_field(json, "git_revision", run.git_revision);
    json << "\"git_dirty\":" << (run.git_dirty ? "true" : "false") << ',';
    string_field(json, "deployment_manifest_sha256", run.deployment_manifest_sha256);
    string_field(json, "binary_sha256", run.binary_sha256);
    string_field(json, "image_id", run.image_id);
    string_field(json, "image_digest", run.image_id);
    string_field(json, "gpu_uuid", run.gpu_uuid);
    string_field(json, "gpu_name", run.gpu_name);
    json << "\"cuda_driver_version\":" << run.cuda_driver_version << ',';
    string_field(json, "kernel_release", run.kernel_release);
    json << "\"manifest_complete\":true}\n";

    return PreparedRunSidecar { metrics_file, sidecar, json.str() };
}

void publish_run_sidecar(const PreparedRunSidecar& prepared)
{
    if (prepared.metrics_file.empty()) {
        return;
    }
    if (prepared.sidecar_file.empty() || prepared.json.empty()) {
        throw std::runtime_error("run sidecar: prepared artifact is incomplete");
    }
    const std::string temporary
        = prepared.sidecar_file + ".tmp." + std::to_string(getpid());
    {
        std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
        if (!output) {
            throw std::runtime_error("run sidecar: cannot open " + temporary);
        }
        output << prepared.json;
        output.close();
        if (!output) {
            std::remove(temporary.c_str());
            throw std::runtime_error("run sidecar: cannot write " + temporary);
        }
    }
    if (std::rename(temporary.c_str(), prepared.sidecar_file.c_str()) != 0) {
        std::remove(temporary.c_str());
        throw std::runtime_error("run sidecar: cannot publish " + prepared.sidecar_file);
    }

    std::cout << "metrics run: " << prepared.metrics_file << std::endl;
}

std::string write_run_sidecar(const std::string& metrics_dir, const RunDescription& run)
{
    const PreparedRunSidecar prepared = prepare_run_sidecar(metrics_dir, run);
    publish_run_sidecar(prepared);
    return prepared.metrics_file;
}

} // namespace determinism_lab
