#include "apps/critical_path/options.hpp"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>

#include <getopt.h>

#include "common/parse_number.hpp"
#include "common/network_identity.hpp"
#include "common/runtime_provenance.hpp"
#include "common/synthetic_contract.hpp"

#ifdef HAVE_HOLOLINK
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>
#endif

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

    bool valid_image_id(const std::string& value)
    {
        return value.rfind("sha256:", 0) == 0 && valid_sha256(value.substr(7));
    }

    bool valid_ai_model(const std::string& value)
    {
        return value == "DA3-SMALL" || value == "DA3-BASE";
    }

    bool valid_git_revision(const std::string& value)
    {
        return value.size() == 40
            && std::all_of(value.begin(), value.end(),
                [](unsigned char c) { return std::isxdigit(c) != 0; });
    }

    bool valid_device_uuid(const std::string& value)
    {
        const bool compact = value.size() == 32
            && std::all_of(value.begin(), value.end(),
                [](unsigned char c) { return std::isxdigit(c) != 0; });
        if (compact) {
            return true;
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

    void usage(const char* program)
    {
        std::cout
            << "Usage: " << program << " [options]" << std::endl
            << "Options:" << std::endl
            << "  -h, --help                  display this information" << std::endl
            << "  --source=roce|v4l2|sim      front-end: HSB/IMX274 (default), USB webcam, or"
            << " synthetic frames" << std::endl
            << "  --transport=auto|roce|sockets|coe|v4l2|sim   ingest to use (default auto; sim"
            << " is never chosen by auto)" << std::endl
            << "  --sim-transport=T           memory|pcie|udp|tcp for --source sim (default"
            << " memory)" << std::endl
            << "  --sim-width=N               synthetic frame width (default 1920)" << std::endl
            << "  --sim-height=N              synthetic frame height (default 1080)" << std::endl
            << "  --sim-bytes=N               synthetic payload size in bytes; overrides"
            << " --sim-height" << std::endl
            << "  --sim-fps=F                 synthetic frame rate (default 60)" << std::endl
            << "  --exposure=N                IMX274 exposure register; -1 keeps the mode default"
            << std::endl
            << "  --analog-gain=N             IMX274 analog gain register; -1 keeps the default"
            << std::endl
            << "  --digital-gain=N            IMX274 digital gain register (default 4).\n"
               "                              A whole-frame multiply: turn this DOWN first\n"
               "                              when a lit scene is blown out"
            << std::endl
            << "  --sim-port=N                loopback port for --sim-transport udp|tcp"
            << " (default 55200)" << std::endl
            << "  --sim-chunk=N               bytes per datagram/write on udp|tcp.\n"
            << "                              0 = the whole frame in one piece (the floor for a\n"
            << "                              socket path); 1472 = one Ethernet MTU unfragmented"
            << " (default 8192)" << std::endl
            << "  --video-device=PATH         V4L2 device for --source v4l2 (default /dev/video0)"
            << std::endl
            << "  --video-width=N             V4L2 width (default 640; must be positive)"
            << std::endl
            << "  --video-height=N            V4L2 height (default 480; must be positive)"
            << std::endl
            << "  --video-format=FOURCC       V4L2 pixel format (default YUYV; e.g. MJPG)"
            << std::endl
            << "  --video-fps=F               V4L2 frame rate (default 30; must be positive)"
            << std::endl
            << "  --hololink=IP               required announced/registered HSB IPv4 address"
            << std::endl
            << "  --ibv-name=NAME             IBV device to use (default roceP4p3s0f1)" << std::endl
            << "  --ibv-port=N                IBV port (default 1)" << std::endl
            << "  --expander-configuration=N  required announced camera index 0..7" << std::endl
            << "  --pattern=N|off             IMX274 test pattern (default 11; 'off' disables)"
            << std::endl
            << "  --frame-limit=N             frames to capture, 0 = unlimited (default 600)"
            << std::endl
            << "  --skip-reset                don't reset the HSB (fast restart; keeps PTP "
               "converged)"
            << std::endl
            << "  --camera-mode=N             0=3840x2160@60 RAW10, 1=1920x1080@60 RAW10,"
            << " 2=3840x2160@60 RAW12 (default 0)" << std::endl
            << "  --critical-kernel=K         off|roi|nbody (default roi)" << std::endl
            << "  --bodies=N                  N-body body count (nbody only)" << std::endl
            << "  --ai-input-size=N           AI branch input resolution, multiple of 14"
            << std::endl
            << "  --static-engine             the TensorRT engine has a FIXED input shape"
            << std::endl
            << "  --load                      enable the Depth Anything GPU-load branch"
            << std::endl
            << "  --show-camera               present a camera-view Holoviz window (needs X11)"
            << std::endl
            << "  --show-depth                present a depth-map Holoviz window (needs --load + "
               "X11)"
            << std::endl
            << "  --engine=PATH               TensorRT engine for --load" << std::endl
            << "  --ai-model=ID               DA3-SMALL|DA3-BASE identity for --load"
            << std::endl
            << "  --knobs=k1,k2,k3            determinism knobs to apply (default none; k4 is not implemented)"
            << std::endl
            << "  --scheduler=greedy|event_based  Holoscan scheduler (legacy busypoll|simple accepted)" << std::endl
            << "  --workers=N                 legacy EBS worker count (default 3)" << std::endl
            << "  --greedy-recession-ms=F     Greedy condition recheck interval" << std::endl
            << "  --ebs-workers=N             EBS worker threads (1..256)" << std::endl
            << "  --ebs-queue-stealing=0|1    EBS queue stealing" << std::endl
            << "  --ebs-postcheck-fastpath=0|1 EBS worker post-check fast path" << std::endl
            << "  --ebs-log-perf-stats=0|1    EBS performance logging" << std::endl
            << "  --dispatcher-policy=other|fifo|rr --dispatcher-priority=N --dispatcher-cpu=N" << std::endl
            << "  --critical-pool=shared|dedicated --critical-policy=other|fifo|rr|deadline" << std::endl
            << "  --critical-priority=N --critical-cpus=LIST --critical-runtime-us=N" << std::endl
            << "  --critical-deadline-us=N --critical-period-us=N" << std::endl
            << "  --ai-pool=shared|dedicated --ai-policy=other|fifo|rr|deadline" << std::endl
            << "  --ai-priority=N --ai-cpus=LIST --ai-runtime-us=N --ai-deadline-us=N --ai-period-us=N" << std::endl
            << "  --pm-qos-latency-us=N       process PM-QoS target; omit to disable" << std::endl
            << "  --critical-flow=backpressure|drop_new|keep_latest --critical-flow-capacity=N" << std::endl
            << "  --ai-flow=backpressure|drop_new|keep_latest --ai-flow-capacity=N" << std::endl
            << "  --ptp-monitor               sample the FPGA PTP offset 1 Hz to a CSV" << std::endl
            << "  --latency-probe             step sensor gain for a physical correlation probe"
            << std::endl
            << "  --log-level=LEVEL           trace|debug|info|warn|error (default info)"
            << std::endl
            << "  --metrics-dir=DIR           write metrics + effective JSON manifest" << std::endl
            << "  --host-id=N                 registry/display slot in wire range 1..255"
            << std::endl
            << "  --device-uuid=ID            stable target identity (required with metrics)"
            << std::endl
            << "  --gpu-target=T              auto|igpu|dgpu assertion against the live GPU"
            << std::endl
            << "  --image-id=sha256:HEX       immutable container ID (launcher-managed)"
            << std::endl
            << "  --cuda-mps-requested=0|1    launcher MPS intent (launcher-managed)"
            << std::endl
            << "  --cuda-mps-active=0|1       verified effective MPS state (launcher-managed)"
            << std::endl
            << "  --git-revision=REV          deployed source revision (launcher-managed)"
            << std::endl
            << "  --git-dirty=0|1             deployed source dirty state (launcher-managed)"
            << std::endl
            << "  --deployment-manifest-sha256=HEX  deployed content hash (launcher-managed)"
            << std::endl
            << "  --binary-sha256=HEX         executable hash (launcher-managed)" << std::endl
            << "  --engine-sha256=HEX         load-engine hash (launcher-managed)"
            << std::endl;
    }

    // Post-parse cross-checks: the things that can only be decided once every flag is known.
    ParseOutcome finalize(Options& o)
    {
#ifdef HAVE_HOLOLINK
        if ((o.camera_mode_index < 0)
            || (o.camera_mode_index >= hololink::sensors::imx274_mode::IMX274_MODE_COUNT)) {
            std::cerr << "Invalid --camera-mode " << o.camera_mode_index << std::endl;
            return ParseOutcome::Failure;
        }
#endif
        if (o.source != "roce" && o.source != "v4l2" && o.source != "sim") {
            std::cerr << "Invalid --source " << o.source << " (expected roce|v4l2|sim)"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.transport != "auto" && o.transport != "roce" && o.transport != "sockets"
            && o.transport != "coe" && o.transport != "v4l2" && o.transport != "sim") {
            std::cerr << "Invalid --transport " << o.transport
                      << " (expected auto|roce|sockets|coe|v4l2|sim)" << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.source == "v4l2" && o.transport != "auto" && o.transport != "v4l2") {
            std::cerr << "--source v4l2 conflicts with --transport " << o.transport << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.source == "sim" && o.transport != "auto" && o.transport != "sim") {
            std::cerr << "--source sim conflicts with --transport " << o.transport << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.source == "roce" && (o.transport == "v4l2" || o.transport == "sim")) {
            std::cerr << "--source roce conflicts with --transport " << o.transport << std::endl;
            return ParseOutcome::Failure;
        }

        // The AI antagonist needs a TensorRT engine, and engines are GPU-architecture specific --
        // one built for the T7000's dGPU is useless on the Thor iGPU or the GB10. When the file is
        // simply absent, InferenceOp fails parameter validation and takes the WHOLE APPLICATION
        // down:
        //
        //   Error in Inference Operator ... Invalid file path: /work/models/da3_DA3-BASE_dgpu.engine
        //
        // That is how the Mini behaved -- it has no engine at all, so asking for the AI workload
        // made the app refuse to start rather than start without it, and the critical path (which
        // needs no engine and is the actual headline measurement) was lost along with it.
        //
        // Never silently turn --load into a no-load run. The requested/effective mismatch would
        // make a perfectly plausible benchmark scientifically invalid.
        if (o.enable_load) {
            std::ifstream engine_probe(o.engine_path, std::ios::binary);
            if (!engine_probe.good()) {
                std::cerr << "\n*** AI workload cannot start: no TensorRT engine at " << o.engine_path
                          << "\n*** Engines are GPU-architecture specific and must be built on (or "
                             "for) this machine."
                          << std::endl;
                return ParseOutcome::Failure;
            }
        }
        if ((o.enable_load && !valid_ai_model(o.ai_model))
            || (!o.enable_load && !o.ai_model.empty())) {
            std::cerr << "--ai-model must be DA3-SMALL or DA3-BASE for a load run, and must "
                         "be omitted without --load"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        const bool valid_engine_hash = valid_sha256(o.engine_sha256);
        if (!o.metrics.metrics_dir.empty()
            && (!valid_device_uuid(o.metrics.device_uuid) || !valid_image_id(o.image_id)
                || !valid_sha256(o.binary_sha256) || o.git_revision.empty()
                || !valid_git_revision(o.git_revision)
                || !valid_sha256(o.deployment_manifest_sha256)
                || (o.enable_load && !valid_engine_hash))) {
            std::cerr << "Metrics recording requires --device-uuid, an immutable "
                         "--image-id=sha256:<64 hex>, a 40-hex --git-revision, "
                         "--deployment-manifest-sha256, --binary-sha256, and a "
                         "valid --engine-sha256 and --ai-model for load runs"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        // The depth-map viz shows the Depth Anything output, which only exists on the load
        // branch. Reject the mismatch rather than mutate the requested configuration.
        if (o.show_depth && !o.enable_load) {
            std::cerr << "--show-depth requires --load (depth comes from the load branch)"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if ((o.ptp_monitor || o.latency_probe)
            && (o.source != "roce" || o.metrics.metrics_dir.empty())) {
            std::cerr << "--ptp-monitor/--latency-probe require an HSB source and --metrics-dir"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        // One front-end, named two ways. Forcing it here means the app never has to reconcile a
        // --source and a --transport that disagree.
        if (o.source == "v4l2" || o.source == "sim") {
            o.transport = o.source;
        }
        // Reject a bad synthetic transport HERE, where the message can name the flag the operator
        // typed. Left to the factory it would surface identically but from inside a source
        // constructor, and left to the operator it would surface thirty seconds later at graph
        // activation -- the same lateness that made a missing CoE `timeout` look like a bridge
        // fault. Cheap to check, and this is the only place that knows a human wrote it.
        if (o.transport == "sim" && o.sim_transport != "memory" && o.sim_transport != "pcie"
            && o.sim_transport != "udp" && o.sim_transport != "tcp") {
            std::cerr << "Invalid --sim-transport " << o.sim_transport
                      << " (expected memory|pcie|udp|tcp)" << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.frame_limit < 0 || o.scheduler_workers <= 0 || o.scheduler_workers > 256
            || (o.scheduler_mode != "busypoll" && o.scheduler_mode != "simple"
                && o.scheduler_mode != "greedy" && o.scheduler_mode != "event_based")) {
            std::cerr << "Invalid frame/scheduler configuration: --frame-limit must be >= 0, "
                         "--workers 1..256, and a supported --scheduler"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        const auto valid_pool = [](const std::string& value) {
            return value == "shared" || value == "dedicated";
        };
        const auto valid_policy = [](const std::string& value) {
            return value == "other" || value == "fifo" || value == "rr" || value == "deadline";
        };
        const auto valid_flow = [](const std::string& value) {
            return value == "backpressure" || value == "drop_new" || value == "keep_latest";
        };
        if (!valid_pool(o.critical_pool) || !valid_pool(o.ai_pool)
            || !valid_policy(o.critical_policy) || !valid_policy(o.ai_policy)
            || (o.dispatcher_policy != "other" && o.dispatcher_policy != "fifo"
                && o.dispatcher_policy != "rr")
            || !valid_flow(o.critical_flow) || !valid_flow(o.ai_flow)
            || o.critical_flow_capacity < 1 || o.critical_flow_capacity > 64
            || o.ai_flow_capacity < 1 || o.ai_flow_capacity > 64
            || (o.critical_flow == "keep_latest" && o.critical_flow_capacity != 1)
            || (o.ai_flow == "keep_latest" && o.ai_flow_capacity != 1)
            || o.pm_qos_latency_us < -1 || o.pm_qos_latency_us > 1000000) {
            std::cerr << "Invalid structured scheduling or branch-flow configuration" << std::endl;
            return ParseOutcome::Failure;
        }
        const auto valid_role_priority = [](const std::string& policy, int priority) {
            return (policy == "fifo" || policy == "rr")
                ? priority >= 1 && priority <= 98 : priority == 0;
        };
        const bool dispatcher_rt = o.dispatcher_policy == "fifo" || o.dispatcher_policy == "rr";
        if ((dispatcher_rt && (o.dispatcher_priority < 2 || o.dispatcher_priority > 99))
            || (!dispatcher_rt && o.dispatcher_priority != 0)
            || !valid_role_priority(o.critical_policy, o.critical_priority)
            || !valid_role_priority(o.ai_policy, o.ai_priority)
            || (o.dispatcher_cpu < -1)
            || (!std::isfinite(o.greedy_check_recession_ms)
                || o.greedy_check_recession_ms < 0 || o.greedy_check_recession_ms > 60000)) {
            std::cerr << "Invalid scheduler policy, priority, CPU, or recession interval"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.runtime_controls_explicit && (o.knob_k1 || o.knob_k2)) {
            std::cerr << "legacy k1/k2 cannot be combined with fine-grained runtime controls"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.workload.bodies <= 0 || o.workload.ai_input_size < 294
            || (o.workload.ai_input_size % 14) != 0) {
            std::cerr << "Invalid workload configuration: --bodies must be > 0 and "
                         "--ai-input-size must be >= 294 and divisible by 14"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.video_width <= 0 || o.video_height <= 0 || !std::isfinite(o.video_fps)
            || o.video_fps <= 0.0 || o.sim_width <= 0 || o.sim_height <= 0
            || !std::isfinite(o.sim_fps) || o.sim_fps <= 0.0 || o.sim_bytes < 0
            || o.sim_chunk < 0 || o.sim_port < 1 || o.sim_port > 65535) {
            std::cerr << "Invalid capture geometry/rate/port/chunk configuration" << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.source == "v4l2" && !valid_v4l2_fourcc(o.video_format)) {
            std::cerr << "Invalid --video-format " << o.video_format
                      << " (expected one to four alphanumeric FOURCC characters)" << std::endl;
            return ParseOutcome::Failure;
        }
        if ((o.source == "v4l2") != valid_lower_sha256(
                o.v4l2_endpoint_fingerprint_sha256)) {
            std::cerr << "V4L2 requires one endpoint fingerprint and other sources forbid it"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        try {
            validate_cuda_mps_runtime(
                o.cuda_mps_requested, o.cuda_mps_active, o.validate_only);
        } catch (const std::exception& e) {
            std::cerr << "Invalid CUDA MPS provenance: " << e.what() << std::endl;
            return ParseOutcome::Failure;
        }
        try {
            (void)resolve_synthetic_geometry(o.sim_width, o.sim_height, o.sim_bytes);
        } catch (const std::exception& e) {
            std::cerr << "Invalid synthetic geometry: " << e.what() << std::endl;
            return ParseOutcome::Failure;
        }
        if (static_cast<int64_t>(o.video_width) * o.video_height * 4
            > kMaxSyntheticFrameBytes) {
            std::cerr << "V4L2 frame exceeds the 32-bit distributed transport limit" << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.source == "roce"
            && (!valid_ipv4_address(o.hololink_ip)
                || o.expander_configuration < 0 || o.expander_configuration > 7)) {
            std::cerr << "HSB source requires explicit --hololink=<IPv4> and "
                         "--expander-configuration=0..7 from discovery/registry"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if ((o.pattern_set && (o.pattern < 0 || o.pattern > 255)) || o.ibv_port == 0
            || o.ibv_port > 255
            || (o.exposure != -1 && (o.exposure < 12 || o.exposure > 65535))
            || (o.analog_gain < -1 || o.analog_gain > 65535)
            || (o.digital_gain != -1 && o.digital_gain != 0 && o.digital_gain != 1
                && o.digital_gain != 2 && o.digital_gain != 4 && o.digital_gain != 8
                && o.digital_gain != 16 && o.digital_gain != 32 && o.digital_gain != 64)) {
            std::cerr << "Invalid sensor controls: pattern/IBV values must fit their wire fields; "
                         "exposure is -1 or 12..65535, analog gain -1..65535, and digital gain "
                         "-1|0|1|2|4|8|16|32|64"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.metrics.host_id <= 0 || o.metrics.host_id > 255) {
            std::cerr << "--host-id must be in the wire range 1..255" << std::endl;
            return ParseOutcome::Failure;
        }
        if (o.critical_core < 0 || o.load_core < 0 || o.dispatcher_core < 0
            || o.critical_sms <= 0 || o.load_sms <= 0) {
            std::cerr << "Invalid knob resource configuration: cores must be >= 0 and SM counts > 0"
                      << std::endl;
            return ParseOutcome::Failure;
        }
        return ParseOutcome::Run;
    }

} // namespace

ParseOutcome parse_options(int argc, char** argv, Options& o)
{
    const struct option long_options[] = {
        { "help", no_argument, nullptr, 'h' },
        { "source", required_argument, nullptr, 0 },
        { "transport", required_argument, nullptr, 0 },
        { "ptp-monitor", no_argument, nullptr, 0 },
        { "latency-probe", no_argument, nullptr, 0 },
        { "scheduler", required_argument, nullptr, 0 },
        { "workers", required_argument, nullptr, 0 },
        { "greedy-recession-ms", required_argument, nullptr, 0 },
        { "ebs-workers", required_argument, nullptr, 0 },
        { "ebs-queue-stealing", required_argument, nullptr, 0 },
        { "ebs-postcheck-fastpath", required_argument, nullptr, 0 },
        { "ebs-log-perf-stats", required_argument, nullptr, 0 },
        { "dispatcher-policy", required_argument, nullptr, 0 },
        { "dispatcher-priority", required_argument, nullptr, 0 },
        { "dispatcher-cpu", required_argument, nullptr, 0 },
        { "critical-pool", required_argument, nullptr, 0 },
        { "critical-policy", required_argument, nullptr, 0 },
        { "critical-priority", required_argument, nullptr, 0 },
        { "critical-cpus", required_argument, nullptr, 0 },
        { "critical-runtime-us", required_argument, nullptr, 0 },
        { "critical-deadline-us", required_argument, nullptr, 0 },
        { "critical-period-us", required_argument, nullptr, 0 },
        { "ai-pool", required_argument, nullptr, 0 },
        { "ai-policy", required_argument, nullptr, 0 },
        { "ai-priority", required_argument, nullptr, 0 },
        { "ai-cpus", required_argument, nullptr, 0 },
        { "ai-runtime-us", required_argument, nullptr, 0 },
        { "ai-deadline-us", required_argument, nullptr, 0 },
        { "ai-period-us", required_argument, nullptr, 0 },
        { "pm-qos-latency-us", required_argument, nullptr, 0 },
        { "critical-flow", required_argument, nullptr, 0 },
        { "critical-flow-capacity", required_argument, nullptr, 0 },
        { "ai-flow", required_argument, nullptr, 0 },
        { "ai-flow-capacity", required_argument, nullptr, 0 },
        { "critical-kernel", required_argument, nullptr, 0 },
        { "bodies", required_argument, nullptr, 0 },
        { "ai-input-size", required_argument, nullptr, 0 },
        // Must match the engine: dynamic-shape (DA3) vs fixed-shape (the Spark's DAv2 ViT-S).
        { "static-engine", no_argument, nullptr, 0 },
        { "no-result-sync", no_argument, nullptr, 0 },
        { "knobs", required_argument, nullptr, 0 },
        { "critical-core", required_argument, nullptr, 0 },
        { "load-core", required_argument, nullptr, 0 },
        { "dispatcher-core", required_argument, nullptr, 0 },
        { "critical-sms", required_argument, nullptr, 0 },
        { "load-sms", required_argument, nullptr, 0 },
        { "sim-transport", required_argument, nullptr, 0 },
        { "sim-width", required_argument, nullptr, 0 },
        { "sim-height", required_argument, nullptr, 0 },
        { "sim-bytes", required_argument, nullptr, 0 },
        { "sim-fps", required_argument, nullptr, 0 },
        { "exposure", required_argument, nullptr, 0 },
        { "analog-gain", required_argument, nullptr, 0 },
        { "digital-gain", required_argument, nullptr, 0 },
        { "sim-port", required_argument, nullptr, 0 },
        { "sim-chunk", required_argument, nullptr, 0 },
        { "video-device", required_argument, nullptr, 0 },
        { "video-width", required_argument, nullptr, 0 },
        { "video-height", required_argument, nullptr, 0 },
        { "video-format", required_argument, nullptr, 0 },
        { "video-fps", required_argument, nullptr, 0 },
        { "v4l2-endpoint-fingerprint-sha256", required_argument, nullptr, 0 },
        { "hololink", required_argument, nullptr, 0 },
        { "ibv-name", required_argument, nullptr, 0 },
        { "ibv-port", required_argument, nullptr, 0 },
        { "expander-configuration", required_argument, nullptr, 0 },
        { "pattern", required_argument, nullptr, 0 },
        { "frame-limit", required_argument, nullptr, 0 },
        { "skip-reset", no_argument, nullptr, 0 },
        { "camera-mode", required_argument, nullptr, 0 },
        { "load", no_argument, nullptr, 0 },
        { "show-camera", no_argument, nullptr, 0 },
        { "show-depth", no_argument, nullptr, 0 },
        { "validate-only", no_argument, nullptr, 0 },
        { "engine", required_argument, nullptr, 0 },
        { "engine-sha256", required_argument, nullptr, 0 },
        { "ai-model", required_argument, nullptr, 0 },
        { "git-revision", required_argument, nullptr, 0 },
        { "git-dirty", required_argument, nullptr, 0 },
        { "deployment-manifest-sha256", required_argument, nullptr, 0 },
        { "binary-sha256", required_argument, nullptr, 0 },
        { "image-id", required_argument, nullptr, 0 },
        { "cuda-mps-requested", required_argument, nullptr, 0 },
        { "cuda-mps-active", required_argument, nullptr, 0 },
        { "metrics-dir", required_argument, nullptr, 0 },
        { "host-id", required_argument, nullptr, 0 },
        { "device-uuid", required_argument, nullptr, 0 },
        { "gpu-target", required_argument, nullptr, 0 },
        { "log-level", required_argument, nullptr, 0 },
        { 0, 0, nullptr, 0 },
    };

    // getopt_long accepts unique abbreviations (for example --transp) by design. That is useful
    // for interactive tools and unsafe for a benchmark launcher: adding a new option can change
    // what an old command means. Require every long option to match the declared contract exactly.
    for (int i = 1; i < argc; ++i) {
        const std::string token(argv[i]);
        if (token == "--") {
            if (i + 1 < argc) {
                std::cerr << "Unexpected positional argument: " << argv[i + 1] << std::endl;
                return ParseOutcome::Failure;
            }
            break;
        }
        if (token.rfind("--", 0) == 0) {
            const size_t equals = token.find('=');
            const std::string name
                = token.substr(2, equals == std::string::npos ? std::string::npos : equals - 2);
            const struct option* exact = nullptr;
            for (const struct option* p = long_options; p->name != nullptr; ++p) {
                if (name == p->name) {
                    exact = p;
                    break;
                }
            }
            if (!exact) {
                std::cerr << "Unknown option --" << name << std::endl;
                return ParseOutcome::Failure;
            }
            if (exact->has_arg == required_argument && equals == std::string::npos) {
                if (i + 1 >= argc) {
                    std::cerr << "Missing value for --" << name << std::endl;
                    return ParseOutcome::Failure;
                }
                // A required value may legitimately begin with '-' (for example
                // --exposure -1). Do not mistake it for another option during this exact-name
                // preflight; getopt_long will consume and convert it below.
                ++i;
            }
        } else if (!token.empty() && token[0] == '-' && token != "-h") {
            std::cerr << "Unknown option " << token << std::endl;
            return ParseOutcome::Failure;
        } else if (token != "-h") {
            std::cerr << "Unexpected positional argument: " << token << std::endl;
            return ParseOutcome::Failure;
        }
    }
    opterr = 0;
    bool knobs_seen = false;
    while (true) {
        int option_index = 0;
        const int c = getopt_long(argc, argv, "h", long_options, &option_index);
        if (c == -1) {
            break;
        }
        const std::string argument(optarg ? optarg : "");
        if (c == 'h') {
            usage(argv[0]);
            return ParseOutcome::Exit;
        }
        if (c != 0) {
            usage(argv[0]);
            return ParseOutcome::Failure;
        }
        const std::string name(long_options[option_index].name);
        try {
            if (name == "source") {
                o.source = argument;
            } else if (name == "transport") {
                o.transport = argument;
            } else if (name == "sim-transport") {
                o.sim_transport = argument;
            } else if (name == "sim-width") {
                o.sim_width = parse_int_exact(argument);
            } else if (name == "sim-height") {
                o.sim_height = parse_int_exact(argument);
            } else if (name == "sim-bytes") {
                o.sim_bytes = parse_int64_exact(argument);
            } else if (name == "sim-fps") {
                o.sim_fps = parse_double_exact(argument);
            } else if (name == "exposure") {
                o.exposure = parse_int_exact(argument);
            } else if (name == "analog-gain") {
                o.analog_gain = parse_int_exact(argument);
            } else if (name == "digital-gain") {
                o.digital_gain = parse_int_exact(argument);
            } else if (name == "sim-port") {
                o.sim_port = parse_int_exact(argument);
            } else if (name == "sim-chunk") {
                o.sim_chunk = parse_int64_exact(argument);
            } else if (name == "ptp-monitor") {
                o.ptp_monitor = true;
            } else if (name == "latency-probe") {
                o.latency_probe = true;
            } else if (name == "scheduler") {
                o.scheduler_mode = argument;
                if (argument == "greedy" || argument == "event_based") {
                    o.runtime_controls_explicit = true;
                }
            } else if (name == "workers") {
                o.scheduler_workers = parse_int_exact(argument);
            } else if (name == "greedy-recession-ms") {
                o.greedy_check_recession_ms = parse_double_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "ebs-workers") {
                o.scheduler_workers = parse_int_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "ebs-queue-stealing"
                || name == "ebs-postcheck-fastpath" || name == "ebs-log-perf-stats") {
                if (argument != "0" && argument != "1") {
                    throw std::invalid_argument("expected 0 or 1");
                }
                const bool enabled = argument == "1";
                if (name == "ebs-queue-stealing") o.ebs_queue_stealing = enabled;
                if (name == "ebs-postcheck-fastpath") o.ebs_worker_postcheck_fastpath = enabled;
                if (name == "ebs-log-perf-stats") o.ebs_log_perf_stats = enabled;
                o.runtime_controls_explicit = true;
            } else if (name == "dispatcher-policy") {
                o.dispatcher_policy = argument;
                o.runtime_controls_explicit = true;
            } else if (name == "dispatcher-priority") {
                o.dispatcher_priority = parse_int_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "dispatcher-cpu") {
                o.dispatcher_cpu = parse_int_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "critical-pool" || name == "ai-pool") {
                (name == "critical-pool" ? o.critical_pool : o.ai_pool) = argument;
                o.runtime_controls_explicit = true;
            } else if (name == "critical-policy" || name == "ai-policy") {
                (name == "critical-policy" ? o.critical_policy : o.ai_policy) = argument;
                o.runtime_controls_explicit = true;
            } else if (name == "critical-priority" || name == "ai-priority") {
                (name == "critical-priority" ? o.critical_priority : o.ai_priority)
                    = parse_int_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "critical-cpus" || name == "ai-cpus") {
                (name == "critical-cpus" ? o.critical_cpus : o.ai_cpus) = argument;
                o.runtime_controls_explicit = true;
            } else if (name == "critical-runtime-us" || name == "ai-runtime-us") {
                (name == "critical-runtime-us" ? o.critical_runtime_us : o.ai_runtime_us)
                    = parse_uint64_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "critical-deadline-us" || name == "ai-deadline-us") {
                (name == "critical-deadline-us" ? o.critical_deadline_us : o.ai_deadline_us)
                    = parse_uint64_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "critical-period-us" || name == "ai-period-us") {
                (name == "critical-period-us" ? o.critical_period_us : o.ai_period_us)
                    = parse_uint64_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "pm-qos-latency-us") {
                o.pm_qos_latency_us = parse_int_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "critical-flow" || name == "ai-flow") {
                (name == "critical-flow" ? o.critical_flow : o.ai_flow) = argument;
                o.runtime_controls_explicit = true;
            } else if (name == "critical-flow-capacity" || name == "ai-flow-capacity") {
                (name == "critical-flow-capacity"
                        ? o.critical_flow_capacity : o.ai_flow_capacity) = parse_int_exact(argument);
                o.runtime_controls_explicit = true;
            } else if (name == "critical-kernel") {
                if ((argument != "off") && (argument != "roi") && (argument != "nbody")) {
                    std::cerr << "Invalid --critical-kernel " << argument
                              << " (expected off|roi|nbody)" << std::endl;
                    return ParseOutcome::Failure;
                }
                o.workload.kernel = argument;
            } else if (name == "bodies") {
                o.workload.bodies = parse_int_exact(argument);
            } else if (name == "static-engine") {
                o.workload.dynamic_input_dims = false;
            } else if (name == "ai-input-size") {
                o.workload.ai_input_size = parse_int_exact(argument);
                if (o.workload.ai_input_size % 14 != 0) {
                    std::cerr << "Invalid --ai-input-size " << o.workload.ai_input_size
                              << ": must be a multiple of 14 (ViT patch size)" << std::endl;
                    return ParseOutcome::Failure;
                }
            } else if (name == "no-result-sync") {
                o.metrics.result_sync = false;
            } else if (name == "knobs") {
                if (knobs_seen) {
                    std::cerr << "--knobs may be specified only once" << std::endl;
                    return ParseOutcome::Failure;
                }
                knobs_seen = true;
                // comma-separated knob names (case-sensitive): e.g. --knobs=k1,k3. Selects which
                // determinism knobs are applied AND reports them in the .json sidecar so the
                // dashboard lights the K1..K4 tags. Empty/"none" => all knobs off.
                std::stringstream ss(argument);
                std::string tok;
                bool saw_none = false;
                while (std::getline(ss, tok, ',')) {
                    if (tok == "k1") {
                        o.knob_k1 = true;
                    } else if (tok == "k2") {
                        o.knob_k2 = true;
                    } else if (tok == "k3") {
                        o.knob_k3 = true;
                    } else if (tok == "k4") {
                        std::cerr << "K4 is not implemented; refusing to label it active"
                                  << std::endl;
                        return ParseOutcome::Failure;
                    } else if (tok == "none") {
                        saw_none = true;
                    } else if (!tok.empty()) {
                        std::cerr << "Unknown knob \"" << tok << "\" (expected k1|k2|k3)"
                                  << std::endl;
                        return ParseOutcome::Failure;
                    }
                }
                if (saw_none && (o.knob_k1 || o.knob_k2 || o.knob_k3)) {
                    std::cerr << "--knobs=none cannot be combined with active knobs" << std::endl;
                    return ParseOutcome::Failure;
                }
            } else if (name == "critical-core") {
                o.critical_core = parse_int_exact(argument);
            } else if (name == "load-core") {
                o.load_core = parse_int_exact(argument);
            } else if (name == "dispatcher-core") {
                o.dispatcher_core = parse_int_exact(argument);
            } else if (name == "critical-sms") {
                o.critical_sms = parse_int_exact(argument);
            } else if (name == "load-sms") {
                o.load_sms = parse_int_exact(argument);
            } else if (name == "video-device") {
                o.video_device = argument;
            } else if (name == "video-width") {
                o.video_width = parse_int_exact(argument);
            } else if (name == "video-height") {
                o.video_height = parse_int_exact(argument);
            } else if (name == "video-format") {
                o.video_format = argument;
            } else if (name == "video-fps") {
                o.video_fps = parse_double_exact(argument);
            } else if (name == "v4l2-endpoint-fingerprint-sha256") {
                o.v4l2_endpoint_fingerprint_sha256 = argument;
            } else if (name == "hololink") {
                o.hololink_ip = argument;
            } else if (name == "ibv-name") {
                o.ibv_name = argument;
            } else if (name == "ibv-port") {
                const uint64_t port = parse_uint64_exact(argument);
                if (port > 255) {
                    throw std::out_of_range("expected 1..255");
                }
                o.ibv_port = static_cast<uint32_t>(port);
            } else if (name == "expander-configuration") {
                o.expander_configuration = parse_int_exact(argument);
            } else if (name == "pattern") {
                if ((argument == "off") || (argument == "none")) {
                    o.pattern_set = false;
                } else {
                    o.pattern = parse_int_exact(argument);
                    o.pattern_set = true;
                }
            } else if (name == "frame-limit") {
                o.frame_limit = parse_int64_exact(argument);
            } else if (name == "skip-reset") {
                o.skip_reset = true;
            } else if (name == "camera-mode") {
                o.camera_mode_index = parse_int_exact(argument);
            } else if (name == "load") {
                o.enable_load = true;
            } else if (name == "show-camera") {
                o.show_camera = true;
            } else if (name == "show-depth") {
                o.show_depth = true;
            } else if (name == "validate-only") {
                o.validate_only = true;
            } else if (name == "engine") {
                o.engine_path = argument;
            } else if (name == "engine-sha256") {
                o.engine_sha256 = argument;
            } else if (name == "ai-model") {
                o.ai_model = argument;
            } else if (name == "git-revision") {
                o.git_revision = argument;
            } else if (name == "git-dirty") {
                if (argument != "0" && argument != "1") {
                    throw std::invalid_argument("expected 0 or 1");
                }
                o.git_dirty = argument == "1";
            } else if (name == "deployment-manifest-sha256") {
                o.deployment_manifest_sha256 = argument;
            } else if (name == "binary-sha256") {
                o.binary_sha256 = argument;
            } else if (name == "image-id") {
                o.image_id = argument;
            } else if (name == "cuda-mps-requested") {
                if (argument != "0" && argument != "1") {
                    throw std::invalid_argument("expected 0 or 1");
                }
                o.cuda_mps_requested = argument == "1";
            } else if (name == "cuda-mps-active") {
                if (argument != "0" && argument != "1") {
                    throw std::invalid_argument("expected 0 or 1");
                }
                o.cuda_mps_active = argument == "1";
            } else if (name == "metrics-dir") {
                o.metrics.metrics_dir = argument;
            } else if (name == "host-id") {
                o.metrics.host_id = parse_int64_exact(argument);
            } else if (name == "device-uuid") {
                o.metrics.device_uuid = argument;
            } else if (name == "gpu-target") {
                if (argument != "auto" && argument != "igpu" && argument != "dgpu") {
                    std::cerr << "Invalid --gpu-target " << argument
                              << " (expected auto|igpu|dgpu)" << std::endl;
                    return ParseOutcome::Failure;
                }
                o.metrics.expected_gpu_target = argument;
            } else if (name == "log-level") {
                if (argument == "trace") {
                    o.log_level = holoscan::LogLevel::TRACE;
                } else if (argument == "debug") {
                    o.log_level = holoscan::LogLevel::DEBUG;
                } else if (argument == "info") {
                    o.log_level = holoscan::LogLevel::INFO;
                } else if (argument == "warn") {
                    o.log_level = holoscan::LogLevel::WARN;
                } else if (argument == "error") {
                    o.log_level = holoscan::LogLevel::ERROR;
                } else {
                    std::cerr << "Unhandled log level \"" << argument << "\"" << std::endl;
                    return ParseOutcome::Failure;
                }
            }
        } catch (const std::exception& e) {
            std::cerr << "Invalid value for --" << name << ": " << e.what() << std::endl;
            return ParseOutcome::Failure;
        }
    }
    if (optind < argc) {
        std::cerr << "Unexpected positional argument: " << argv[optind] << std::endl;
        return ParseOutcome::Failure;
    }
    return finalize(o);
}

} // namespace determinism_lab
