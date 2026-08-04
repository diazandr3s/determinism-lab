#include "apps/critical_path/options.hpp"

#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>

#include <getopt.h>

#ifdef HAVE_HOLOLINK
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>
#endif

namespace determinism_lab {

namespace {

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
            << "  --video-width=N             V4L2 width (default 640; 0 = device default)"
            << std::endl
            << "  --video-height=N            V4L2 height (default 480; 0 = device default)"
            << std::endl
            << "  --video-format=FOURCC       V4L2 pixel format (default YUYV; e.g. MJPG)"
            << std::endl
            << "  --video-fps=F               V4L2 frame rate (default 30; 0 = device default)"
            << std::endl
            << "  --hololink=IP               IP address of the HSB (default 192.168.0.3)"
            << std::endl
            << "  --ibv-name=NAME             IBV device to use (default roceP4p3s0f1)" << std::endl
            << "  --ibv-port=N                IBV port (default 1)" << std::endl
            << "  --expander-configuration=N  I2C expander configuration (default 1)" << std::endl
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
            << "  --knobs=k1,k2,k3,k4         determinism knobs to apply (default none)"
            << std::endl
            << "  --scheduler=busypoll|simple EBS mode (default busypoll)" << std::endl
            << "  --workers=N                 EBS worker threads (default 3)" << std::endl
            << "  --ptp-monitor               sample the FPGA PTP offset 1 Hz to a CSV" << std::endl
            << "  --latency-probe             step sensor gain to measure true end-to-end latency"
            << std::endl
            << "  --log-level=LEVEL           trace|debug|info|warn|error (default info)"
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
        // The antagonist is optional by construction, so treat a missing engine as "cannot run the
        // antagonist" and carry on measuring, loudly. Silently continuing would be worse: the demo
        // would look like it was running under load when it was not.
        if (o.enable_load) {
            std::ifstream engine_probe(o.engine_path, std::ios::binary);
            if (!engine_probe.good()) {
                std::cerr << "\n*** AI workload DISABLED: no TensorRT engine at " << o.engine_path
                          << "\n*** Engines are GPU-architecture specific and must be built on (or "
                             "for) this machine."
                          << "\n*** Continuing with the critical path only -- the AI Workload chart "
                             "will stay empty.\n"
                          << std::endl;
                o.enable_load = false;
                o.show_depth = false;
            }
        }
        // The depth-map viz shows the Depth Anything output, which only exists on the load
        // branch; without --load there is nothing to display, so ignore --show-depth.
        if (o.show_depth && !o.enable_load) {
            std::cerr << "--show-depth requires --load (depth comes from the load branch); "
                         "ignoring --show-depth."
                      << std::endl;
            o.show_depth = false;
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
        { "engine", required_argument, nullptr, 0 },
        { "metrics-dir", required_argument, nullptr, 0 },
        { "host-id", required_argument, nullptr, 0 },
        { "gpu-target", required_argument, nullptr, 0 },
        { "log-level", required_argument, nullptr, 0 },
        { 0, 0, nullptr, 0 },
    };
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
                o.sim_width = std::stoi(argument);
            } else if (name == "sim-height") {
                o.sim_height = std::stoi(argument);
            } else if (name == "sim-bytes") {
                o.sim_bytes = std::stoll(argument);
            } else if (name == "sim-fps") {
                o.sim_fps = std::stod(argument);
            } else if (name == "exposure") {
                o.exposure = std::stoi(argument);
            } else if (name == "analog-gain") {
                o.analog_gain = std::stoi(argument);
            } else if (name == "digital-gain") {
                o.digital_gain = std::stoi(argument);
            } else if (name == "sim-port") {
                o.sim_port = std::stoi(argument);
            } else if (name == "sim-chunk") {
                o.sim_chunk = std::stoll(argument);
            } else if (name == "ptp-monitor") {
                o.ptp_monitor = true;
            } else if (name == "latency-probe") {
                o.latency_probe = true;
            } else if (name == "scheduler") {
                o.scheduler_mode = argument;
            } else if (name == "workers") {
                o.scheduler_workers = std::stoi(argument);
            } else if (name == "critical-kernel") {
                if ((argument != "off") && (argument != "roi") && (argument != "nbody")) {
                    std::cerr << "Invalid --critical-kernel " << argument
                              << " (expected off|roi|nbody)" << std::endl;
                    return ParseOutcome::Failure;
                }
                o.workload.kernel = argument;
            } else if (name == "bodies") {
                o.workload.bodies = std::stoi(argument);
            } else if (name == "static-engine") {
                o.workload.dynamic_input_dims = false;
            } else if (name == "ai-input-size") {
                o.workload.ai_input_size = std::stoi(argument);
                if (o.workload.ai_input_size % 14 != 0) {
                    std::cerr << "Invalid --ai-input-size " << o.workload.ai_input_size
                              << ": must be a multiple of 14 (ViT patch size)" << std::endl;
                    return ParseOutcome::Failure;
                }
            } else if (name == "no-result-sync") {
                o.metrics.result_sync = false;
            } else if (name == "knobs") {
                // comma-separated knob names (case-sensitive): e.g. --knobs=k1,k3. Selects which
                // determinism knobs are applied AND reports them in the .json sidecar so the
                // dashboard lights the K1..K4 tags. Empty/"none" => all knobs off.
                std::stringstream ss(argument);
                std::string tok;
                while (std::getline(ss, tok, ',')) {
                    if (tok == "k1") {
                        o.knob_k1 = true;
                    } else if (tok == "k2") {
                        o.knob_k2 = true;
                    } else if (tok == "k3") {
                        o.knob_k3 = true;
                    } else if (tok == "k4") {
                        o.knob_k4 = true;
                    } else if (!tok.empty() && (tok != "none")) {
                        std::cerr << "warning: unknown knob \"" << tok << "\" (expected k1..k4)"
                                  << std::endl;
                    }
                }
            } else if (name == "critical-core") {
                o.critical_core = std::stoi(argument);
            } else if (name == "load-core") {
                o.load_core = std::stoi(argument);
            } else if (name == "dispatcher-core") {
                o.dispatcher_core = std::stoi(argument);
            } else if (name == "critical-sms") {
                o.critical_sms = std::stoi(argument);
            } else if (name == "load-sms") {
                o.load_sms = std::stoi(argument);
            } else if (name == "video-device") {
                o.video_device = argument;
            } else if (name == "video-width") {
                o.video_width = std::stoi(argument);
            } else if (name == "video-height") {
                o.video_height = std::stoi(argument);
            } else if (name == "video-format") {
                o.video_format = argument;
            } else if (name == "video-fps") {
                o.video_fps = std::stod(argument);
            } else if (name == "hololink") {
                o.hololink_ip = argument;
            } else if (name == "ibv-name") {
                o.ibv_name = argument;
            } else if (name == "ibv-port") {
                o.ibv_port = std::stoul(argument);
            } else if (name == "expander-configuration") {
                o.expander_configuration = std::stoi(argument);
            } else if (name == "pattern") {
                if ((argument == "off") || (argument == "none")) {
                    o.pattern_set = false;
                } else {
                    o.pattern = std::stoi(argument);
                    o.pattern_set = true;
                }
            } else if (name == "frame-limit") {
                o.frame_limit = std::stoll(argument);
            } else if (name == "skip-reset") {
                o.skip_reset = true;
            } else if (name == "camera-mode") {
                o.camera_mode_index = std::stoi(argument);
            } else if (name == "load") {
                o.enable_load = true;
            } else if (name == "show-camera") {
                o.show_camera = true;
            } else if (name == "show-depth") {
                o.show_depth = true;
            } else if (name == "engine") {
                o.engine_path = argument;
            } else if (name == "metrics-dir") {
                o.metrics.metrics_dir = argument;
            } else if (name == "host-id") {
                o.metrics.host_id = std::stoll(argument);
            } else if (name == "gpu-target") {
                o.metrics.gpu_target = (argument == "igpu") ? 1 : 2;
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
    return finalize(o);
}

} // namespace determinism_lab
