/*
 * The per-run metrics file and its JSON sidecar.
 *
 * Every run writes results/run_<timestamp>_<uuid>_host<N>.bin plus a .json describing the configuration
 * that produced it. The dashboard tails the newest .bin and reads the .json to label it -- which
 * front-end, which GPU, which knobs, which kernel, and above all WHICH WIRE VERSION.
 *
 * WHY THIS IS SHARED
 * ------------------
 * Both applications wrote this, separately, with two hand-maintained fprintf format strings over
 * the same fifteen fields. The wire version appears in both. That is the field whose whole job is
 * to stop a reader from misinterpreting a record layout -- and keeping two copies of it is the
 * same bet that has already cost this project three separate tools: when MetricsRecord went from
 * v2 to v3, smoke_test.py, clock_ratio.py and transport_soak.py each kept reading 56-byte strides
 * over 64-byte records and each produced confident, wrong numbers.
 *
 * One writer means the sidecar cannot disagree with itself about what a run is.
 *
 * The sidecar is an EFFECTIVE configuration contract. Callers must fill it only after validation
 * and source selection; requested values have separate names where they remain useful provenance.
 * `manifest_complete` means those configuration/provenance fields are complete. It does not claim
 * graph activation: the collector proves critical/AI execution from records. Viewer activation
 * has no durable native signal yet and must remain unknown rather than being inferred here.
 */
#ifndef DETERMINISM_LAB_COMMON_RUN_SIDECAR_HPP
#define DETERMINISM_LAB_COMMON_RUN_SIDECAR_HPP

#include <cstdint>
#include <string>

namespace determinism_lab {

struct RunDescription {
    int64_t host_id = 1;
    std::string device_uuid; // immutable target identity; host_id is only a registry/display slot
    int64_t source = 0;      // metrics_wire.hpp Source
    int64_t gpu_target = 0;  // metrics_wire.hpp GpuTarget
    int64_t knobs = 0;       // knob bitmask, b0 = load
    bool load = false;
    bool show_camera = false;
    bool show_depth = false;
    bool distributed = false;
    int camera_mode = 0;
    int64_t frame_limit = 0;
    std::string kernel = "roi";
    int bodies = 0;
    int ai_input_size = 0;

    // Effective run manifest fields. The legacy fields above remain so older collectors can still
    // identify wire-v3 runs, while new collectors can refuse requested/effective mismatches.
    std::string application_id = "critical-path";
    std::string topology = "single";
    std::string requested_source = "roce";
    std::string effective_source = "hsb"; // hsb | v4l2 | sim
    std::string transport = "auto";        // effective ingest implementation
    std::string sim_transport;
    // Effective V4L2 pixel format. Empty for every non-V4L2 source.
    std::string video_format;
    // Privacy-safe target-local digest of the exact V4L2 endpoint used by this run.
    std::string v4l2_endpoint_fingerprint_sha256;
    int width = 0;
    int height = 0;
    double fps = 0.0;
    double deadline_ms = 0.0;
    int64_t sim_chunk = 0;
    bool pattern_enabled = false;
    int pattern = 0;
    int exposure = -1;
    int analog_gain = -1;
    int digital_gain = -1;
    bool ptp_locked = false;
    bool ptp_warm_start = false;
    int64_t ptp_offset_ns = 0;
    bool dynamic_input_dims = true;
    bool result_sync = true;
    std::string scheduler = "busypoll";
    int workers = 3;
    std::string knobs_requested;
    int64_t knobs_effective = 0;
    // Exact effective K3 partitions. Both are zero when K3 is inactive; K3 activation is
    // fail-closed, so positive values reached graph construction without being rounded.
    int critical_sms = 0;
    int load_sms = 0;
    // CUDA MPS is a launcher-owned host service rather than a graph knob. Preserve both intent
    // and the verified effective launch state so consumers never infer it from environment.
    bool cuda_mps_requested = false;
    bool cuda_mps_active = false;
    std::string engine_path;
    std::string engine_sha256;
    std::string ai_model;
    std::string git_revision = "unknown";
    bool git_dirty = false;
    std::string deployment_manifest_sha256;
    std::string binary_sha256;
    std::string image_id;
    std::string gpu_uuid;
    std::string gpu_name;
    int cuda_driver_version = 0;
    std::string kernel_release = "unknown";
};

// Two-phase publication keeps provenance behind graph construction. prepare_run_sidecar validates
// the manifest and reserves unique artifact names but performs no filesystem write;
// publish_run_sidecar atomically exposes the JSON only after compose_graph() has successfully
// created every requested thread pool/resource.
struct PreparedRunSidecar {
    std::string metrics_file;
    std::string sidecar_file;
    std::string json;
};

PreparedRunSidecar prepare_run_sidecar(
    const std::string& metrics_dir, const RunDescription& run);
void publish_run_sidecar(const PreparedRunSidecar& prepared);

/*
 * Atomically write <metrics_dir>/run_<ts>_<uuid>_host<N>.json and return the matching .bin path.
 *
 * Returns an empty string when metrics_dir is empty, which is the "not recording" case and not an
 * error. Throws when a requested sidecar cannot be written: an unlabelled metrics stream is not a
 * valid benchmark. The .bin itself is created later by InstrumentationOp.
 */
std::string write_run_sidecar(const std::string& metrics_dir, const RunDescription& run);

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_RUN_SIDECAR_HPP
