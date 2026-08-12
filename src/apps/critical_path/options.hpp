/*
 * What critical_path can be asked to do, and how to read it off a command line.
 *
 * WHY THIS IS ITS OWN FILE
 * ------------------------
 * main() was ~530 lines doing three unrelated jobs: reading the command line, bringing up a
 * sensor bridge, and constructing an application. Two of those are gone from it now -- bring-up
 * lives in capture/bridge_bringup.hpp because BOTH apps need it, and this file holds the third.
 *
 * The separation is not only about length. This option surface is the app's CONTRACT with
 * run_app.sh, the dashboard control adapter, and native contract tests, which build these lists.
 * When it was buried mid-function, "what flags does this accept?" meant scrolling a 300-line
 * else-if chain inside a function that also retained CUDA contexts. Now it is a struct you can
 * read in one screen and a table next to it.
 *
 * The hazard this arrangement is meant to keep visible: critical_path_distributed must ACCEPT every flag
 * run_app.sh passes, because the launcher hands the same list to both topologies. It does not
 * have to act on them, but a flag missing from its table is not ignored -- glibc resolves unknown
 * long options by PREFIX, so `--load` once silently became `--load-core`, ate the next argv token
 * and died in std::stoi. Adding an option here means checking that table too.
 */
#ifndef DETERMINISM_LAB_APPS_CRITICAL_UNDER_LOAD_OPTIONS_HPP
#define DETERMINISM_LAB_APPS_CRITICAL_UNDER_LOAD_OPTIONS_HPP

#include <cstdint>
#include <string>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

// Config for the per-run metrics file (the dashboard pulls it over SSH).
struct MetricsConfig {
    std::string metrics_dir;  // empty => stream disabled
    std::string metrics_file; // computed: <dir>/run_<ts>_<uuid>_host<N>.bin
    int64_t host_id = 1;      // opaque wire slot 1..255; never a physical device identity
    std::string device_uuid;  // stable target identity supplied by the launcher
    int64_t source = 3;       // 0=usb 1=linux 2=coe 3=roce
    int64_t gpu_target = 2;   // 0=n/a 1=igpu 2=dgpu
    std::string expected_gpu_target = "auto"; // assertion only; the live CUDA probe is recorded
    int64_t knobs = 0;        // KnobBit bitmask
    // Default: D2H+sync makes t2 a host-resident result. --no-result-sync enqueues no D2H copy,
    // leaves the result unavailable, and makes the entire diagnostic row invalid for comparison.
    bool result_sync = true;
};

// Which critical-path kernel runs between receive and measure, plus its tuning dial.
// The measurement (t1 -> t2) is identical for every option, so they are directly comparable:
//   off   = no critical compute at all (pure pipeline floor)
//   roi   = 128^2 ROI mean (trivial; the original lightweight kernel)
//   nbody = all-pairs N-body step, N^2 work (the tunable heavy kernel)
struct WorkloadConfig {
    std::string kernel = "roi"; // off | roi | nbody
    int32_t bodies = 65536;     // nbody only
    // AI-branch input resolution. The antagonist runs at frame rate, so this is what decides how
    // much of each 16.7 ms frame period it occupies -- its intensity dial. Depth Anything V3
    // exports a genuinely dynamic-shape graph, so ONE engine serves every size here.
    // Measured on the T7000 dGPU with DA3-BASE: 294=15% of the frame budget, 504=21%,
    // 714=36%, 1008=82%, 1400=209% (deliberately over budget, so the soft-real-time
    // AI branch misses its deadline while the hard-real-time critical path holds).
    int32_t ai_input_size = 714; // must be a multiple of 14 (ViT patch size)
    // Does the engine take a DYNAMIC input shape? This must agree with the engine actually
    // loaded, and there is no safe universal default -- the two settings fail in opposite ways:
    //
    //   dynamic engine + false -> "Input tensor preprocessed has rank: 3, Model expects rank 4"
    //   static engine  + true  -> setInputShape "engineDims.nbDims == dims.nbDims" check fails
    //
    // DA3 exports a dynamic graph (one engine serves every ai_input_size), so true is the normal
    // field default. A fixed-shape engine still requires --static-engine and an exactly matching
    // input size; run_app.sh keeps those two choices together.
    bool dynamic_input_dims = true;
};

struct Options {
    // ---- sensor bridge -----------------------------------------------------------------------
    // Physical identity has no bench-specific fallback. run_app.sh supplies the enumerated pair;
    // direct HSB invocations must pass both flags explicitly.
    std::string hololink_ip;
    std::string ibv_name = "roceP4p3s0f1";
    uint32_t ibv_port = 1;
    int32_t expander_configuration = -1;
    int32_t pattern = 11;
    bool pattern_set = true;
    bool skip_reset = false;
    int camera_mode_index = 0;
    // SENSOR IMAGE CONTROLS, for the HSB/IMX274 path. Register values, applied after the SDK's
    // configure() has set this mode's defaults.
    //
    // -1 means "leave whatever configure() chose". That is the right default for exposure and
    // analog gain: the mode tables are the vendor's and we have no better number.
    //
    // digital_gain defaults to 4 because that is what this bring-up has always applied -- copied
    // from hololink's imx274_player example -- and changing it silently would move every image
    // this lab has ever produced. It is a 4x multiply on the whole frame, so it is also the first
    // thing to turn down when a scene is blown out.
    int32_t exposure = -1;
    int32_t analog_gain = -1;
    int32_t digital_gain = 4;

    // ---- front-end ---------------------------------------------------------------------------
    // "roce" = HSB/IMX274 (default, needs HAVE_HOLOLINK); "v4l2" = USB webcam;
    // "sim" = synthetic frames, for a machine with neither.
    std::string source = "roce";
    // Which ingest to use, resolved at RUNTIME rather than baked in by an #ifdef. "auto" picks
    // the fastest the machine can actually do now, so cabling an RDMA NIC changes a config value
    // instead of requiring a rebuild. "sim" is never picked by auto -- see capture_factory.cpp.
    std::string transport = "auto";
    std::string video_device = "/dev/video0";
    int32_t video_width = 640;
    int32_t video_height = 480;
    std::string video_format = "YUYV"; // fourcc; e.g. YUYV (uncompressed) or MJPG
    double video_fps = 30.0;
    std::string v4l2_endpoint_fingerprint_sha256;

    // ---- synthetic front-end (--source sim) ----------------------------------------------------
    // Two dials, because they are the two things that decide what ingest costs: how much data, and
    // what carries it. sim_bytes wins over sim_height when set -- dialling payload size should not
    // require knowing that 8 MB of RGBA at 1920 wide is 1092 rows.
    std::string sim_transport = "memory"; // memory | pcie | udp | tcp
    int32_t sim_width = 1920;
    int32_t sim_height = 1080;
    int64_t sim_bytes = 0; // > 0 overrides sim_height
    double sim_fps = 60.0;
    int32_t sim_port = 55200; // loopback port for the udp/tcp transports
    // Payload per datagram/write on udp|tcp, and a real axis rather than a tuning constant: it
    // decides how many syscalls a frame costs, so it separates per-CALL overhead from per-BYTE
    // cost. 0 (or >= the frame) sends the whole frame in ONE piece -- the floor for a socket
    // path. 1472 is the largest that fits a 1500-byte Ethernet MTU without IP fragmentation, so
    // it is the closest this gets to a real NIC. 8192, the default, is neither: on loopback
    // (MTU 65536) it is still one datagram, so it reproduces a similar NUMBER of send() calls per
    // frame and nothing else. It is a middle point, not a realistic one.
    int64_t sim_chunk = 8192;

    // ---- what to run -------------------------------------------------------------------------
    int64_t frame_limit = 600;
    bool enable_load = false;
    bool show_camera = false;
    bool show_depth = false;
    bool validate_only = false; // launcher preflight: validate without touching capture hardware
    // Depth Anything V3 SMALL: Apache-2.0, and its ONNX export is genuinely dynamic-shape, so a
    // single engine covers every --ai-input-size. (DA2 needed one static engine per size.)
    std::string engine_path = "/work/models/da3_DA3-BASE_dgpu.engine";
    std::string engine_sha256;
    // Stable catalog identity. Never derive benchmark identity from a filename: operators may
    // install engines under arbitrary paths, while results still need an exact comparable model.
    std::string ai_model;
    std::string git_revision = "unknown";
    bool git_dirty = false;
    std::string deployment_manifest_sha256;
    std::string binary_sha256;
    std::string image_id;
    bool cuda_mps_requested = false;
    bool cuda_mps_active = false;
    WorkloadConfig workload;
    MetricsConfig metrics;

    // ---- instruments (opt-in; each one perturbs what it measures) -----------------------------
    // Sample the FPGA PTP offset once a second into results/ptp_host<N>.csv, to tell clock drift
    // from real latency growth from PTP being knocked over. Off by default: an unrequested device
    // transaction per second is exactly the kind of thing that quietly widens a tail and gets
    // blamed on something else.
    bool ptp_monitor = false;
    // Step the sensor gain periodically and record the host write time. The first detected pixel
    // response gives an independent physical-response bound, not exact photon-to-memory latency.
    bool latency_probe = false;

    // ---- scheduler ---------------------------------------------------------------------------
    std::string scheduler_mode = "busypoll"; // legacy busypoll|simple, or greedy|event_based
    int scheduler_workers = 3; // EBS worker_thread_number; 1 = single-thread chain
    bool runtime_controls_explicit = false;
    double greedy_check_recession_ms = 0.0;
    bool ebs_queue_stealing = true;
    bool ebs_worker_postcheck_fastpath = true;
    bool ebs_log_perf_stats = false;
    std::string dispatcher_policy = "other";
    int dispatcher_priority = 0;
    int dispatcher_cpu = -1;
    std::string critical_pool = "shared", critical_policy = "other", critical_cpus;
    int critical_priority = 0;
    uint64_t critical_runtime_us = 0, critical_deadline_us = 0, critical_period_us = 0;
    std::string ai_pool = "shared", ai_policy = "other", ai_cpus;
    int ai_priority = 0;
    uint64_t ai_runtime_us = 0, ai_deadline_us = 0, ai_period_us = 0;
    int pm_qos_latency_us = -1;
    std::string critical_flow = "backpressure", ai_flow = "backpressure";
    int critical_flow_capacity = 1, ai_flow_capacity = 1;

    // ---- determinism knobs (Stage E), each independently toggleable at runtime ----------------
    // k1 = RT priority, k2 = scheduler thread pinning,
    // k3 = CUDA green context (SM partition). K4 is intentionally rejected until an
    // implementation exists: recording an unimplemented knob as active invalidates a run.
    // Defaults for cores/SMs are the risk-spike-validated values for the T7000 dGPU
    // (188 SMs; SM partitions must be multiples of 4). run_app.sh overrides per host.
    bool knob_k1 = false, knob_k2 = false, knob_k3 = false;
    int critical_core = 7, load_core = 9; // isolated cores for the critical vs load workers
    int dispatcher_core = 5;              // EBS dispatcher core (must not be a worker)
    int critical_sms = 16, load_sms = 168; // green-context SM split (dGPU: [16,168])

    holoscan::LogLevel log_level = holoscan::LogLevel::INFO;
};

/*
 * What the caller should do next.
 *
 * Three outcomes rather than a bool, because "--help was given" and "the arguments were wrong"
 * both stop the program but must not share an exit status: dashboard and labctl evidence paths read
 * it, and a --help that exits non-zero looks like a launch failure.
 */
enum class ParseOutcome {
    Run,      // options are valid; proceed
    Exit,     // nothing to do (e.g. --help); exit successfully
    Failure,  // bad arguments; exit non-zero
};

/*
 * Read argv into `out`, then apply the cross-checks that need the whole picture:
 *
 *   - a missing TensorRT engine fails a requested load run instead of silently changing it
 *   - --show-depth without --load fails (depth comes from the load branch)
 *   - --source v4l2 forces the transport, so the two flags cannot disagree
 *
 * Diagnostics go to stderr as they are found; the caller only needs the outcome.
 */
ParseOutcome parse_options(int argc, char** argv, Options& out);

} // namespace determinism_lab

#endif // DETERMINISM_LAB_APPS_CRITICAL_UNDER_LOAD_OPTIONS_HPP
