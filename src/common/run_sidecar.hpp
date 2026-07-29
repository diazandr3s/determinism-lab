/*
 * The per-run metrics file and its JSON sidecar.
 *
 * Every run writes results/run_<timestamp>_host<N>.bin plus a .json describing the configuration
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
 * NOTE ON VALUES: this shares the FORMAT, not the values. Each caller fills the fields exactly as
 * it did before, including where a value looks questionable (critical_path_distributed reports knobs=0 even
 * when knobs are applied). Changing what a run reports is a decision about the dashboard, not a
 * refactor, and belongs in its own commit where it can be seen.
 */
#ifndef DETERMINISM_LAB_COMMON_RUN_SIDECAR_HPP
#define DETERMINISM_LAB_COMMON_RUN_SIDECAR_HPP

#include <cstdint>
#include <string>

namespace determinism_lab {

struct RunDescription {
    int64_t host_id = 1;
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
};

/*
 * Write <metrics_dir>/run_<ts>_host<N>.json and return the matching .bin path.
 *
 * Returns an empty string when metrics_dir is empty, which is the "not recording" case and not an
 * error. The .bin itself is created later by InstrumentationOp; this only settles the name, and it
 * has to happen BEFORE the graph is built because the dashboard discovers a run by its sidecar.
 */
std::string write_run_sidecar(const std::string& metrics_dir, const RunDescription& run);

} // namespace determinism_lab

#endif // DETERMINISM_LAB_COMMON_RUN_SIDECAR_HPP
