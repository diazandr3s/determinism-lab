/*
 * critical_path_distributed: the SAME measured pipeline as critical_path, split across processes.
 *
 * TWO ORDINARY HOLOSCAN APPLICATIONS, one per role, with the holohub UCXX operators carrying the
 * frame between them:
 *
 *   --role critical : RoceReceiver -> CsiToBayer -> <critical kernel> -> Instrumentation
 *                                          \___ UcxxSenderOp ___
 *   --role ai       :        UcxxReceiverOp ___/  -> preprocess -> DepthAnything -> sink
 *
 * WHY NOT HOLOSCAN'S DISTRIBUTED FRAGMENTS: the earlier `critical_distributed` used
 * make_fragment + cross-fragment add_flow + --driver/--worker, and measured p50 90.6 ms on the
 * critical path versus 1.05 ms single-app -- ~86x worse. Root cause was
 * AppDriver::exclude_cuda_ipc_transport_on_igpu(), which force-disables CUDA IPC for the WHOLE
 * application on any iGPU-bearing platform. IGX Thor always qualifies, even with every fragment
 * pinned to the dGPU, so each 16.6 MB Bayer frame took a device->host->device round trip
 * synchronously on the critical scheduler. See AGENTS.md for the target boundary.
 *
 * There is no AppDriver here. Each role is a plain holoscan::Application, so that code path never
 * runs and UCX is free to negotiate CUDA transports. The vendored ucxx_endpoint.cpp is written
 * for exactly this: it performs an out-of-band TCP address exchange specifically so that
 * "UCX can negotiate and enable all available transports correctly (e.g. CUDA not being used even
 * when it is the best option)".
 *
 * Three further properties we get for free, all of which were open problems in the fragment build:
 *   - the sender is ASYNCHRONOUS (max_in_flight, default 1), so it does not block the critical
 *     path's scheduler -- which is exactly where all 90 ms of the fragment regression sat;
 *   - blocking=false means the sender DROPS while the AI side is absent or slow, instead of
 *     applying backpressure to the critical path;
 *   - the two processes are independent, so the AI app can be started, killed and restarted
 *     without touching the critical app (the fragment driver tore down every worker when one
 *     failed).
 *
 * Launch (critical listens; start it first, then attach the AI app):
 *   critical_path_distributed --role critical --ucxx-port 13337 [--metrics-dir ...]
 *   critical_path_distributed --role ai       --ucxx-host 127.0.0.1 --ucxx-port 13337
 *
 * STATUS (2026-07-26): WORKING AND MEASURED.
 *
 *   critical path t2-t1, AI running at 36% GPU / 188 W in a separate process AND container:
 *     UCXX distributed :  p50 1.06 ms   std 0.34   max  2.14   (n=57)
 *     single-app       :  p50 1.05 ms   std 0.24   max  2.36
 *     FRAGMENT build   :  p50 90.56 ms  std 5.09   max 102.75
 *
 * The critical path is statistically indistinguishable from the single-app baseline while the
 * antagonist saturates the same GPU from another process. That is the V2 claim, proven.
 *
 * Transport confirmed from UCX_PROTO_INFO, not assumed:
 *     rendezvous data send from cuda/GPU0 to cuda
 *       1..inf | zero-copy flushed write to remote | cuda_ipc/cuda
 * i.e. genuine CUDA IPC zero-copy. No host round trip, which is what the fragment build could
 * not do.
 *
 * TWO THINGS THAT MUST BE RIGHT OR THIS SILENTLY FALLS BACK / FAILS:
 *
 *  1. THE CONTAINERS NEED --pid=host (as well as --ipc=host). CUDA IPC validates the peer
 *     process, so without a shared PID namespace cuda_ipc is not even instantiated: it appears
 *     ZERO times in the UCX log, UCX silently falls back to the RoCE NIC, and every receive then
 *     dies with
 *         ibv_reg_mr(...) failed: Bad address
 *         failed to register address ... (cuda) on md[6]=roceP4p3s0f1 (md supports: host)
 *     because that NIC's memory domain cannot register device memory. Adding --pid=host was the
 *     single change that took this from 0% GPU to a fully working AI branch.
 *
 *  2. serialize_tensor.cpp had a stride bug (fixed locally). holoscan::Tensor::strides() returns
 *     BYTES, but upstream multiplied by bytes_per_element as if they were elements, doubling
 *     every stride. See the LOCAL FIX comment there.
 *
 * NOTE ON UCX_TLS: `all` is correct here -- UCX picks cuda_ipc on its own once --pid=host lets it.
 * Do NOT hand-restrict UCX_TLS to cuda_ipc,cuda_copy,sm,self: that removes every
 * active-message-capable transport and the endpoint handshake fails with "no am bcopy". If you
 * restrict it at all, keep tcp in the list for the control path.
 */

#include <getopt.h>
#include <sys/utsname.h>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <iostream>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>

// Sensor-bridge BRING-UP only. The receiver and CSI-converter headers that used to be here went
// with the ingest chain into src/capture, so like critical_path this file no longer names a
// single hololink operator.
#ifdef HAVE_HOLOLINK
#include "capture/bridge_bringup.hpp"
#endif

#include <holoscan/holoscan.hpp>
#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/holoviz/holoviz.hpp>
#include <holoscan/operators/inference/inference.hpp>

#include "capture/capture_source.hpp"
// For resolve_sim_geometry(): the consumer roles have no source object to ask, so they resolve the
// synthetic geometry with the same function the producer does rather than a second copy of the
// rule. Two copies is how the UCXX receive buffer was sized for 4K Bayer on a webcam host.
#include "capture/synthetic_source.hpp"
#include "workload/gpu_workload.hpp"

#include "operators/ucxx_send_receive/receiver_op/ucxx_receiver_op.hpp"
#include "operators/ucxx_send_receive/sender_op/ucxx_sender_op.hpp"
#include "operators/ucxx_send_receive/ucxx_endpoint.hpp"

#include "common/metrics_wire.hpp"
#include "common/network_identity.hpp"
#include "common/parse_number.hpp"
#include "common/platform_probe.hpp"
#include "common/run_sidecar.hpp"
#include "common/runtime_provenance.hpp"
#include "common/synthetic_contract.hpp"
#include "knobs/knobs.hpp"
#include "operators/ai_benchmark/ai_benchmark.hpp"
#include "operators/branch_flow/branch_flow.hpp"
#include "operators/arrival_stamp/arrival_stamp.hpp"
#include "operators/prep_stamp/prep_stamp.hpp"
#include "operators/depth_colorize/depth_colorize.hpp"
#include "operators/gpu_load/null_sink.hpp"
#include "operators/instrumentation/instrumentation.hpp"
#include "operators/nbody/nbody.hpp"
#include "operators/roi_reduce/roi_reduce.hpp"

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

struct Config {
    std::string role = "critical"; // critical | ai | camviz | depthviz
    // Front-end. "roce" = HSB/IMX274 (T7000, Mini). "v4l2" = USB webcam (DGX Spark), which has
    // no HSB, no PTP and no Bayer stage -- so it has no photon->memory measurement either, and
    // its frame preparation is a format conversion rather than a demosaic.
    // "sim" = synthetic frames, for a machine with neither a bridge nor a camera.
    std::string source = "roce";
    // Ingest implementation for the HSB source. `source` identifies the physical front-end;
    // `transport` identifies how its frames reach the host.
    std::string transport = "auto";
    std::string video_device = "/dev/video0";
    int32_t video_width = 1920;
    int32_t video_height = 1080;
    std::string video_format = "MJPG";
    float video_fps = 30.0F;
    std::string v4l2_endpoint_fingerprint_sha256;
    // Synthetic front-end (--source sim). Carried here for the same reason video_* is: the
    // CONSUMER roles are separate processes with no source object to ask, and they need the
    // payload size to size their UCXX receive buffer.
    std::string sim_transport = "memory";
    int32_t sim_width = 1920;
    int32_t sim_height = 1080;
    int64_t sim_bytes = 0;
    double sim_fps = 60.0;
    int32_t sim_port = 55200;
    int64_t sim_chunk = 8192;
    int32_t exposure = -1;
    int32_t analog_gain = -1;
    int32_t digital_gain = 4;
    int32_t pattern = 11;
    bool pattern_set = true;
    std::string hololink_ip;
    bool skip_reset = false;
    std::string ibv_name = "roceP4p3s0f1";
    uint32_t ibv_port = 1;
    int32_t expander_configuration = -1;
    int64_t frame_limit = 0;
    int camera_mode_index = 0;
    std::string kernel = "roi"; // off | roi | nbody
    int32_t bodies = 65536;
    std::string engine_path = "/work/models/da3_DA3-BASE_dgpu.engine";
    std::string engine_sha256;
    std::string ai_model;
    std::string git_revision = "unknown";
    bool git_dirty = false;
    std::string deployment_manifest_sha256;
    std::string binary_sha256;
    std::string image_id;
    bool cuda_mps_requested = false;
    bool cuda_mps_active = false;
    int32_t ai_input_size = 714;
    bool dynamic_input_dims = true;
    bool enable_load = false;
    std::string metrics_file;
    // Same convention as critical_path so the dashboard can discover these runs: given a
    // directory, write <dir>/run_<ts>_<uuid>_host<N>.bin plus its effective manifest sidecar.
    std::string metrics_dir;
    std::string ai_metrics_file;
    std::string knobs; // comma list: k1,k2,k3
    determinism_lab::KnobConfig knob_cfg;
    int64_t host_id = 1;
    std::string device_uuid;
    std::string expected_gpu_target = "auto";
    int64_t gpu_target = determinism_lab::kGpuUnknown;
    std::string gpu_uuid;
    std::string gpu_name;
    int cuda_driver_version = 0;
    // Viz roles are opt-in per stream: the sender only exists if the corresponding viewer was
    // requested, so an unused viewer costs the producer nothing.
    bool show_camera = false;
    bool show_depth = false;
    bool validate_only = false; // launcher preflight; never touches capture hardware
    bool result_sync = true;
    std::string scheduler_mode = "busypoll";
    int scheduler_workers = 3;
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
    bool ptp_monitor = false;
    bool latency_probe = false;
    holoscan::LogLevel log_level = holoscan::LogLevel::INFO;

    // UCXX transport. Producers LISTEN and consumers CONNECT, so a producer can come up first
    // (the critical role owns the ~40 s FPGA reset + PTP convergence) and run standalone until
    // its consumers attach. Three independent streams, each its own endpoint + port + tag:
    //   base+0  critical -> ai        : 4K Bayer frame
    //   base+1  critical -> camviz    : the same Bayer frame (camviz does its own demosaic, so
    //                                   that GPU work lands in the VIZ process -- which is the
    //                                   point once the viewers move to the iGPU)
    //   base+2  ai       -> depthviz  : the Depth Anything output tensor
    // Note the depth viewer hangs off the AI role, not the critical one: it needs the INFERENCE
    // result, and routing it that way keeps the critical path down to at most two senders.
    std::string ucxx_host = "127.0.0.1";
    int ucxx_port = 13337;
    uint64_t ucxx_tag = 1;
    // UcxxReceiverOp needs a FIXED payload buffer size, and it must be >= the real payload or
    // every receive fails with "Message truncated".
    //
    // One 4K frame of 16-bit Bayer, packed: 3840 * 2160 * 2 = 16,588,800.
    //
    // This was briefly 2x larger because upstream serialize_tensor.cpp double-counted
    // bytes_per_element in the stride calculation, inflating both the strides and the payload
    // size. Fixed locally -- see the LOCAL FIX comment in
    // external/operators/ucxx_send_receive/serialize_tensor.cpp.
    int frame_bytes = 3840 * 2160 * 2;
    // Payload actually sent for this front-end. HSB sends packed 4K 16-bit Bayer; the webcam
    // path sends RGBA8888 at the capture resolution.
    /*
     * Does this front-end put RGBA on the wire, rather than raw Bayer?
     *
     * A PREDICATE, not a list of front-end names repeated at each site. There were two such sites
     * -- the AI role's CFA phase and the camera viewer's demosaic branch -- each spelled
     * `source == "v4l2"`, and both were silently wrong the moment a second RGBA front-end existed:
     * the viewer would have tried to demosaic already-demosaiced pixels, and on a host with no
     * hololink that branch does not even compile. Consumers should ask what the frames ARE, not
     * which device produced them.
     */
    bool sends_rgba() const { return source == "v4l2" || source == "sim"; }

    int frame_width() const
    {
        if (source == "sim") {
            int width = sim_width, height = sim_height;
            determinism_lab::resolve_sim_geometry(sim_bytes, width, height);
            return width;
        }
        return source == "v4l2" ? video_width : (camera_mode_index == 1 ? 1920 : 3840);
    }

    int frame_height() const
    {
        if (source == "sim") {
            int width = sim_width, height = sim_height;
            determinism_lab::resolve_sim_geometry(sim_bytes, width, height);
            return height;
        }
        return source == "v4l2" ? video_height : (camera_mode_index == 1 ? 1080 : 2160);
    }

    double effective_fps() const
    {
        return source == "sim" ? sim_fps : (source == "v4l2" ? video_fps : 60.0);
    }

    int wire_bytes() const
    {
        if (source == "sim") {
            // The SAME geometry resolution the source itself does, so the receive buffer matches
            // what actually arrives. Getting this wrong is not subtle -- UcxxReceiverOp fails
            // every receive with "Message truncated" -- but it is silent until the first frame,
            // which is why the rule lives in one function that both sides call.
            int w = sim_width, h = sim_height;
            determinism_lab::resolve_sim_geometry(sim_bytes, w, h);
            return static_cast<int>(static_cast<int64_t>(w) * h * 4); // validated <= INT32_MAX
        }
        return source == "v4l2"
            ? static_cast<int>(static_cast<int64_t>(video_width) * video_height * 4)
            : frame_bytes;
    }

    // CFA phase and CSI packing of the frames arriving over UCXX.
    //
    // The consumer roles (ai, camviz) are separate PROCESSES with no camera object to ask, and
    // these were hardcoded to bayer=3 / pixel_format=0. Both are wrong for the IMX274:
    // hololink::csi::BayerFormat is RGGB=1 (the enum is deliberately aligned with NPP's
    // NppiBayerGridPosition, which is what BayerDemosaicOp's bayer_grid_pos takes), and 3 is
    // GRBG -- a different phase, so colours are reconstructed from the wrong neighbours and the
    // camera view looks subtly but definitely wrong. PixelFormat is RAW_8=0, RAW_10=1, RAW_12=2,
    // and every IMX274 60 fps mode is RAW_10, so 0 mis-describes the packing as well.
    //
    // Defaults are the IMX274's real values; overridable for a different sensor or the 12-bit
    // mode. NativeImx274Sensor reports RGGB for every mode, so only pixel_format varies.
    int bayer_format = 1; // hololink::csi::BayerFormat::RGGB
    int pixel_format = 1; // hololink::csi::PixelFormat::RAW_10
    bool pixel_format_explicit = false;
};

// ---------------------------------------------------------------------------------------------
// Role "critical": the measured path, plus a UCXX tee to the AI app. An ordinary Application --
// no fragments, no driver.
// ---------------------------------------------------------------------------------------------
class CriticalApp : public holoscan::Application {
public:
    CriticalApp(const Config& cfg, const determinism_lab::CaptureConfig& capture)
        : cfg_(cfg)
        , capture_cfg_(capture)
    {
    }

    /*
     * ONE graph, both front-ends.
     *
     * This class used to hold compose_v4l2() and compose_hsb(), ~300 lines that built the same
     * shape twice -- ingest, prep stamp, kernel, instrumentation, UCXX tee -- differing only in
     * how pixels arrived. That is the identical duplication critical_path carried until
     * UsbBaselineApp was deleted, and it had the identical consequence: the webcam path's UCXX
     * sender needed tensor_name="frame" and nobody noticed for months, because the HSB copy emits
     * unnamed tensors and worked. Every frame was dropped with "No sendable buffer found in input
     * message" while the consumer waited forever.
     *
     * With ingest behind CaptureSource, the front-end difference is one call: the source reports
     * what it names its output, and the sender asks.
     */
    void compose() override
    {
        using namespace holoscan;

        auto condition = cfg_.frame_limit
            ? std::static_pointer_cast<Condition>(
                  make_condition<CountCondition>("count", cfg_.frame_limit))
            : std::static_pointer_cast<Condition>(make_condition<BooleanCondition>("ok", true));

        // K3 (green context) if requested, otherwise an explicit stream pool -- GXF's internal
        // default caps at 5 streams and the prep chain pushes the critical branch past that, at
        // which point allocation fails silently every frame.
        auto gc = determinism_lab::make_green_context_pools(*this, cfg_.knob_cfg);
        ArgList crit_stream;
        crit_stream.add(Arg("cuda_stream_pool",
            gc.active ? gc.critical
                      : make_resource<CudaStreamPool>("sp_critical", 0, 0, 0, 1, 24)));

        // INGEST. 8 blocks for the same reason as everywhere else: the count has to cover the
        // pipeline's in-flight depth, which the SLOWEST consumer sets, not the operator owning
        // the pool.
        determinism_lab::CaptureConfig cap_cfg = capture_cfg_;
        cap_cfg.stream = crit_stream;
        cap_cfg.condition = condition;
        cap_cfg.pool_blocks = 8;
        auto frame_prep_timing =
            make_resource<determinism_lab::FramePrepTimingPool>("frame_prep_timing");
        cap_cfg.frame_prep_timing = frame_prep_timing;
        auto capture = determinism_lab::make_capture_source(cap_cfg);
        const auto graph = capture->compose(*this);
        std::cout << "capture: " << capture->description() << std::endl;

        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp",
            Arg("timing", frame_prep_timing), crit_stream);
        std::shared_ptr<Operator> critical_op = make_kernel(crit_stream);
        auto instrumentation = make_operator<determinism_lab::InstrumentationOp>("instrumentation",
            Arg("record_capacity", int64_t { 4096 }), Arg("print_every", int64_t { 60 }),
            Arg("metrics_file", cfg_.metrics_file), Arg("result_sync", cfg_.result_sync),
            Arg("timing", frame_prep_timing));

        std::shared_ptr<Operator> critical_ingress = graph.prepared;
        std::string critical_ingress_port = graph.prepared_port;
        std::shared_ptr<determinism_lab::BranchFlowGateOp> critical_flow_gate;
        if (cfg_.knob_cfg.critical_flow != "backpressure") {
            critical_flow_gate = make_operator<determinism_lab::BranchFlowGateOp>(
                "critical_flow_gate");
            add_flow(critical_ingress, critical_flow_gate,
                { { critical_ingress_port, "input" } });
            critical_ingress = critical_flow_gate;
            critical_ingress_port = "output";
        }
        add_flow(critical_ingress, prep_stamp, { { critical_ingress_port, "input" } });
        if (critical_op) {
            add_flow(prep_stamp, critical_op, { { "output", "input" } });
            add_flow(critical_op, instrumentation, { { "output", "input" } });
        } else {
            add_flow(prep_stamp, instrumentation, { { "output", "input" } });
        }

        // The UCXX tee. listen=true: this side is the server, so it can be up and measuring
        // before the AI app exists. blocking=false so a missing or slow AI app causes DROPS
        // rather than backpressure into the critical path -- the single most important setting
        // in this file.
        //
        // tensor_name MUST match what the upstream operator named its output: UcxxSenderOp
        // resolves the buffer BY NAME (resolveEntityBuffer) and its default of "" only matches an
        // unnamed tensor. Asking the source removes the chance of getting it right on one
        // front-end and silently wrong on the other, which is exactly what happened before.
        const std::string tee_tensor = capture->tee_tensor_name();
        auto endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint",
            // All distributed roles are sibling containers in the same host network namespace.
            // Do not expose the unauthenticated UCXX control listener beyond this measured host.
            Arg("hostname", std::string("127.0.0.1")), Arg("port", cfg_.ucxx_port),
            Arg("listen", true));
        auto sender = make_operator<ops::UcxxSenderOp>("ucxx_sender", Arg("endpoint", endpoint),
            Arg("tag", cfg_.ucxx_tag), Arg("blocking", false), Arg("tensor_name", tee_tensor),
            Arg("max_in_flight", uint64_t { 1 }));
        // The tee carries no metadata: a second metadata consumer off the stamp races
        // MetadataDictionary::update under the multithreaded scheduler (same reason the
        // single-process build disables metadata on its whole load branch).
        sender->enable_metadata(false);

        // Tee at graph.tee, which on the sensor-bridge path is the CORRECTED Bayer frame rather
        // than the CSI converter's output. ImageProcessorOp works IN PLACE, so a sender reading
        // the converter was serialising a frame that the correction was concurrently rewriting --
        // a race that corrupted whatever the consumer roles received. Sending the corrected frame
        // also means the consumers no longer repeat the correction.
        add_flow(graph.tee, sender, { { graph.tee_port, "in" } });

        // Second tee, only if the camera viewer was asked for. Same async/non-blocking contract
        // as the AI tee, so a stalled or absent viewer cannot push back on the critical path.
        if (cfg_.show_camera) {
            auto cam_endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint_cam",
                Arg("hostname", std::string("127.0.0.1")), Arg("port", cfg_.ucxx_port + 1),
                Arg("listen", true));
            auto cam_sender = make_operator<ops::UcxxSenderOp>("ucxx_sender_cam",
                Arg("endpoint", cam_endpoint), Arg("tag", cfg_.ucxx_tag + 2),
                Arg("blocking", false), Arg("tensor_name", tee_tensor),
                Arg("max_in_flight", uint64_t { 1 }));
            cam_sender->enable_metadata(false);
            add_flow(graph.tee, cam_sender, { { graph.tee_port, "in" } });
        }

        // K1/K2. The load-branch vector is EMPTY by construction: in this topology the AI workload
        // is a different process entirely, so there is no load branch to pin off the critical core
        // -- the process split has already done that job more thoroughly than K2 can. K2 still
        // gives the critical branch its own pinned worker.
        //
        // The ingest operators come from the source rather than being listed here: which ones
        // exist depends on the transport, so a hand-maintained list goes stale the first time one
        // is added.
        std::vector<std::shared_ptr<Operator>> critical_ops = graph.operators;
        critical_ops.push_back(std::static_pointer_cast<Operator>(prep_stamp));
        critical_ops.push_back(std::static_pointer_cast<Operator>(instrumentation));
        if (critical_flow_gate) {
            critical_ops.push_back(std::static_pointer_cast<Operator>(critical_flow_gate));
        }
        if (critical_op) {
            critical_ops.push_back(critical_op);
        }
        determinism_lab::apply_thread_pinning(*this, cfg_.knob_cfg, critical_ops, {});
    }

    std::shared_ptr<holoscan::Operator> make_kernel(const holoscan::ArgList& stream_args)
    {
        using namespace holoscan;
        if (cfg_.kernel == "nbody") {
            return make_operator<determinism_lab::NBodyOp>("nbody", Arg("bodies", cfg_.bodies),
                Arg("roi_width", 128), Arg("roi_height", 128), stream_args);
        }
        if (cfg_.kernel != "off") {
            return make_operator<determinism_lab::RoiReduceOp>("roi_reduce",
                Arg("roi_width", 128), Arg("roi_height", 128), stream_args);
        }
        return nullptr;
    }

private:
    const Config cfg_;
    // Ingest, in one member. This used to be a CUcontext, a Metadata, a DataChannel and a camera
    // -- all hololink types, all built inside compose(), which is why the sensor-bridge graph had
    // to be a separate method behind an #ifdef. Bring-up now happens in main() through
    // BridgeSession, and what reaches this class is a description of where frames come from.
    const determinism_lab::CaptureConfig capture_cfg_;
};

// ---------------------------------------------------------------------------------------------
// Role "ai": the antagonist, in its own process and its own CUDA context. Also an ordinary
// Application; it just gets its frames from UCXX instead of from a camera.
// ---------------------------------------------------------------------------------------------
class AiApp : public holoscan::Application {
public:
    explicit AiApp(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        using namespace holoscan;

        // listen=false: this side connects to the critical app, which is already up.
        // K3 has to be applied HERE TOO, or it is a lie in this topology. A green context only
        // constrains the process that created it: if only the critical process partitions, the
        // critical path is capped to its slice while this process keeps the whole GPU -- the
        // opposite of what the knob claims, and actively harmful once the critical kernel is
        // heavy enough to want SMs. The ai role therefore builds the SAME split and takes
        // partition 1 (the "load" slice).
        auto gc = determinism_lab::make_green_context_pools(*this, cfg_.knob_cfg);
        ArgList ai_stream;
        if (gc.active) {
            ai_stream.add(Arg("cuda_stream_pool", gc.load));
        }

        auto endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint",
            Arg("hostname", cfg_.ucxx_host), Arg("port", cfg_.ucxx_port), Arg("listen", false));
        auto ucxx_receiver = make_operator<ops::UcxxReceiverOp>("ucxx_receiver",
            Arg("endpoint", endpoint), Arg("tag", cfg_.ucxx_tag),
            Arg("buffer_size", cfg_.wire_bytes()), Arg("receive_on_device", true),
            Arg("allocator", make_resource<UnboundedAllocator>("ucxx_pool")));

        // THE ANTAGONIST, from the same factory the single-process build uses.
        //
        // This was ~50 lines duplicating critical_path's load branch: the same demosaic, the same
        // three FormatConverter stages, the same InferenceOp with the same dynamic-shape and
        // CUDA-Graphs settings. Two copies of one chain, and changing the model meant editing
        // both -- which is the exact arrangement that let the webcam path go months without a
        // prep stamp and let the UCXX sender's tensor_name be right in one place and wrong in the
        // other.
        //
        // No ImageProcessorOp here: the critical role corrects ONCE and sends the corrected
        // frame, so repeating it would apply optical-black subtraction and white balance twice.
        //
        // The frame shape comes from what the CRITICAL role sends, which this process cannot ask
        // a CaptureSource about -- it is a different process with no camera. cfg_ carries the
        // description across instead, which is what --bayer-format and --source are for.
        determinism_lab::GpuWorkloadConfig wl_cfg;
        wl_cfg.stream = ai_stream;
        wl_cfg.pool_blocks = 8;
        wl_cfg.frame_width = cfg_.frame_width();
        wl_cfg.frame_height = cfg_.frame_height();
        wl_cfg.bayer_format = cfg_.sends_rgba() ? -1 : cfg_.bayer_format;
        // ALWAYS empty here, on BOTH front-ends, and this is the one place the distributed
        // topology genuinely differs from the single-process one.
        //
        // UcxxSenderOp's `tensor_name` selects WHICH buffer to pick out of the outgoing message;
        // it does not travel with it. UcxxReceiverOp emits what it received as an UNNAMED tensor,
        // so by the time frames reach this process the webcam's "frame" name is gone. Setting it
        // to "frame" here -- the value that is correct on the producing side -- killed the AI role
        // on the Spark with `Tensor 'frame' not found in message.` every run.
        //
        // Worth stating rather than leaving as an empty string with no comment: the name is
        // right on one side of a network hop and wrong on the other, which is not something a
        // reader should have to rediscover.
        wl_cfg.tee_tensor = "";
        wl_cfg.engine_path = cfg_.engine_path;
        wl_cfg.input_size = cfg_.ai_input_size;
        wl_cfg.dynamic_input_dims = cfg_.dynamic_input_dims;
        auto gpu_workload = determinism_lab::make_gpu_workload(wl_cfg);
        const auto wl = gpu_workload->compose(*this);
        std::cout << "workload: " << gpu_workload->description() << std::endl;
        auto inference = wl.result;

        // The AI branch measures itself. In this topology it is its own process, so there is no
        // InstrumentationOp to publish through -- it writes its own metrics stream instead, and
        // the dashboard tails it over ssh exactly like the critical one.
        auto ai_channel = make_resource<determinism_lab::AiLatencyChannel>("ai_channel");
        auto ai_stamp = make_operator<determinism_lab::AiStampOp>(
            "ai_stamp", Arg("channel", ai_channel));
        auto ai_bench = make_operator<determinism_lab::AiBenchmarkOp>("ai_benchmark",
            Arg("channel", ai_channel), Arg("print_every", int64_t { 300 }),
            Arg("metrics_file", cfg_.ai_metrics_file));

        // ai_bench always consumes the inference output, so no discard sink is needed. The
        // depth viewer, when requested, is an ADDITIONAL consumer over UCXX.
        std::shared_ptr<Operator> depth_sender;
        if (cfg_.show_depth) {
            auto depth_endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint_depth",
                Arg("hostname", std::string("127.0.0.1")), Arg("port", cfg_.ucxx_port + 2),
                Arg("listen", true));
            // Same naming contract: InferenceOp emits its result under the name declared in
            // inference_map, so the sender has to be told it rather than defaulting to "".
            depth_sender = make_operator<ops::UcxxSenderOp>("ucxx_sender_depth",
                Arg("endpoint", depth_endpoint), Arg("tag", cfg_.ucxx_tag + 4),
                Arg("blocking", false), Arg("tensor_name", std::string("inference_output")),
                Arg("max_in_flight", uint64_t { 1 }));
        }

        // Metadata OFF on everything in this process. It is a pure antagonist plus its own
        // measurement; nothing here consumes frame metadata, and a second consumer racing
        // MetadataDictionary::update under the multithreaded scheduler segfaults intermittently.
        // The workload's own operators come from the graph rather than a hand-written list.
        std::vector<std::shared_ptr<Operator>> all_ops = wl.operators;
        all_ops.push_back(std::static_pointer_cast<Operator>(ai_stamp));
        all_ops.push_back(std::static_pointer_cast<Operator>(ai_bench));
        all_ops.push_back(std::static_pointer_cast<Operator>(ucxx_receiver));
        if (depth_sender) {
            all_ops.push_back(depth_sender);
        }
        for (auto& op : all_ops) {
            if (op) {
                op->enable_metadata(false);
            }
        }

        std::shared_ptr<Operator> ai_ingress = ucxx_receiver;
        std::string ai_ingress_port = "out";
        std::shared_ptr<determinism_lab::BranchFlowGateOp> ai_flow_gate;
        if (cfg_.knob_cfg.load_flow != "backpressure") {
            ai_flow_gate = make_operator<determinism_lab::BranchFlowGateOp>("ai_flow_gate");
            ai_flow_gate->enable_metadata(false);
            add_flow(ai_ingress, ai_flow_gate, { { ai_ingress_port, "input" } });
            ai_ingress = ai_flow_gate;
            ai_ingress_port = "output";
            all_ops.push_back(std::static_pointer_cast<Operator>(ai_flow_gate));
        }
        add_flow(ai_ingress, ai_stamp, { { ai_ingress_port, "input" } });
        add_flow(ai_stamp, wl.entry, { { "output", wl.entry_port } });
        add_flow(inference, ai_bench, { { wl.result_port, "input" } });
        if (depth_sender) {
            add_flow(inference, depth_sender, { { wl.result_port, "in" } });
        }

        // K2 is a cross-topology contract, not just a bit in the critical sidecar. This process
        // owns the complete AI branch, so every one of its operators runs on the dedicated
        // load-core worker. K1 remains critical-only: this pool always uses default priority.
        determinism_lab::apply_thread_pinning(*this, cfg_.knob_cfg, {}, all_ops);
    }

private:
    const Config cfg_;
};

// ---------------------------------------------------------------------------------------------
// Role "camviz": the camera viewer, in its own process. Receives the raw Bayer frame and does
// its OWN demosaic, so that GPU work belongs to this process -- which is the whole point once
// the viewers move to the Thor iGPU and the dGPU is left compute-only.
// ---------------------------------------------------------------------------------------------
class CamVizApp : public holoscan::Application {
public:
    explicit CamVizApp(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        using namespace holoscan;

        auto endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint",
            Arg("hostname", cfg_.ucxx_host), Arg("port", cfg_.ucxx_port + 1),
            Arg("listen", false));
        auto receiver = make_operator<ops::UcxxReceiverOp>("ucxx_receiver",
            Arg("endpoint", endpoint), Arg("tag", cfg_.ucxx_tag + 2),
            Arg("buffer_size", cfg_.wire_bytes()), Arg("receive_on_device", true),
            Arg("allocator", make_resource<UnboundedAllocator>("ucxx_pool")));
        auto holoviz = make_operator<ops::HolovizOp>("holoviz_camera", Arg("headless", false),
            Arg("framebuffer_srgb", true),
            Arg("window_title", std::string("Determinism Lab -- Camera")));

        // What arrives on the wire depends on the front-end, and this used to assume Bayer
        // unconditionally. The webcam path tees off the FormatConverter, so the frame is already
        // RGBA and displayable -- running a Bayer unpack over it would be wrong even where the
        // operators exist. They do not exist everywhere: ImageProcessorOp comes from hololink,
        // which is not built on a host with no sensor bridge, so the unguarded version also broke
        // the Spark build outright.
        if (cfg_.sends_rgba()) {
            receiver->enable_metadata(false);
            holoviz->enable_metadata(false);
            add_flow(receiver, holoviz, { { "out", "receivers" } });
            return;
        }

#ifdef HAVE_HOLOLINK
        // Corrected upstream by the critical role; this process only demosaics and presents.
        auto demosaic_pool = make_resource<BlockMemoryPool>("demosaic_pool", 1,
            3840UL * 4 * sizeof(uint16_t) * 2160UL, 8);
        auto demosaic = make_operator<ops::BayerDemosaicOp>("demosaic", Arg("pool", demosaic_pool),
            Arg("generate_alpha", true), Arg("alpha_value", 65535),
            Arg("bayer_grid_pos", cfg_.bayer_format),
            Arg("interpolation_mode", 0));

        for (auto& op : { std::static_pointer_cast<Operator>(receiver),
                 std::static_pointer_cast<Operator>(demosaic),
                 std::static_pointer_cast<Operator>(holoviz) }) {
            op->enable_metadata(false);
        }

        add_flow(receiver, demosaic, { { "out", "receiver" } });
        add_flow(demosaic, holoviz, { { "transmitter", "receivers" } });
#else
        throw std::runtime_error(
            "camviz on the HSB path needs the hololink operators, which this build does not have; "
            "use --source v4l2");
#endif
    }

private:
    const Config cfg_;
};

// ---------------------------------------------------------------------------------------------
// Role "depthviz": the depth-map viewer. Fed from the AI role (it needs the inference result,
// not the camera frame), so toggling this viewer never touches the critical process.
// ---------------------------------------------------------------------------------------------
class DepthVizApp : public holoscan::Application {
public:
    explicit DepthVizApp(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        using namespace holoscan;

        // Depth Anything emits (1, 1, H, W) float32 at the selected input resolution.
        const int depth_bytes
            = cfg_.ai_input_size * cfg_.ai_input_size * static_cast<int>(sizeof(float));

        auto endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint",
            Arg("hostname", cfg_.ucxx_host), Arg("port", cfg_.ucxx_port + 2),
            Arg("listen", false));
        auto receiver = make_operator<ops::UcxxReceiverOp>("ucxx_receiver",
            Arg("endpoint", endpoint), Arg("tag", cfg_.ucxx_tag + 4),
            Arg("buffer_size", depth_bytes), Arg("receive_on_device", true),
            Arg("allocator", make_resource<UnboundedAllocator>("ucxx_pool")));

        auto colorize = make_operator<determinism_lab::DepthColorizeOp>("depth_colorize");
        auto holoviz = make_operator<ops::HolovizOp>("holoviz_depth", Arg("headless", false),
            Arg("framebuffer_srgb", true),
            Arg("window_title", std::string("Determinism Lab -- Depth")));

        for (auto& op : { std::static_pointer_cast<Operator>(receiver),
                 std::static_pointer_cast<Operator>(colorize),
                 std::static_pointer_cast<Operator>(holoviz) }) {
            op->enable_metadata(false);
        }

        add_flow(receiver, colorize, { { "out", "input" } });
        add_flow(colorize, holoviz, { { "output", "receivers" } });
    }

private:
    const Config cfg_;
};

} // namespace

int main(int argc, char** argv)
{
    Config cfg;
    const struct option opts[] = {
        { "help", no_argument, nullptr, 'h' },
        { "role", required_argument, nullptr, 0 },
        { "hololink", required_argument, nullptr, 0 },
        { "skip-reset", no_argument, nullptr, 0 },
        { "ibv-name", required_argument, nullptr, 0 },
        { "ibv-port", required_argument, nullptr, 0 },
        { "critical-kernel", required_argument, nullptr, 0 },
        { "bodies", required_argument, nullptr, 0 },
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
        { "ai-input-size", required_argument, nullptr, 0 },
        { "frame-limit", required_argument, nullptr, 0 },
        { "metrics-file", required_argument, nullptr, 0 },
        { "metrics-dir", required_argument, nullptr, 0 },
        { "ai-metrics-file", required_argument, nullptr, 0 },
        { "source", required_argument, nullptr, 0 },
        { "transport", required_argument, nullptr, 0 },
        { "expander-configuration", required_argument, nullptr, 0 },
        { "camera-mode", required_argument, nullptr, 0 },
        // CFA phase / CSI packing of the frames on the wire, for the consumer roles.
        { "bayer-format", required_argument, nullptr, 0 },
        { "csi-pixel-format", required_argument, nullptr, 0 },
        { "video-device", required_argument, nullptr, 0 },
        { "video-width", required_argument, nullptr, 0 },
        { "video-height", required_argument, nullptr, 0 },
        { "video-format", required_argument, nullptr, 0 },
        { "video-fps", required_argument, nullptr, 0 },
        { "v4l2-endpoint-fingerprint-sha256", required_argument, nullptr, 0 },
        // The synthetic front-end's dials. ALL SIX must be here even though only the critical role
        // acts on them: run_app.sh hands the same argument list to every role, and an undeclared
        // long option is not merely ignored -- see the --load note below for what glibc's prefix
        // resolution does with one. "sim-bytes" and "sim-port" in particular would otherwise be
        // hunting for a prefix match among these.
        { "sim-transport", required_argument, nullptr, 0 },
        { "sim-width", required_argument, nullptr, 0 },
        { "sim-height", required_argument, nullptr, 0 },
        { "sim-bytes", required_argument, nullptr, 0 },
        { "sim-fps", required_argument, nullptr, 0 },
        { "sim-port", required_argument, nullptr, 0 },
        // "sim-chunk" was added to the single-process build and NOT here, which is precisely the
        // omission this block's comment warns about: undeclared, glibc would try to resolve it by
        // prefix among the options above. Caught while adding the sensor controls below.
        { "sim-chunk", required_argument, nullptr, 0 },
        { "static-engine", no_argument, nullptr, 0 },
        { "no-result-sync", no_argument, nullptr, 0 },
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
        { "ptp-monitor", no_argument, nullptr, 0 },
        { "latency-probe", no_argument, nullptr, 0 },
        { "log-level", required_argument, nullptr, 0 },
        // Sensor image controls. Only the critical role has a camera, but the launcher hands the
        // same argv to every role, so all three must be declared here.
        { "exposure", required_argument, nullptr, 0 },
        { "analog-gain", required_argument, nullptr, 0 },
        { "digital-gain", required_argument, nullptr, 0 },
        { "knobs", required_argument, nullptr, 0 },
        { "critical-core", required_argument, nullptr, 0 },
        { "load-core", required_argument, nullptr, 0 },
        { "dispatcher-core", required_argument, nullptr, 0 },
        { "critical-sms", required_argument, nullptr, 0 },
        { "load-sms", required_argument, nullptr, 0 },
        // Shared launcher flags. These must be declared AND applied; accepting then ignoring one
        // makes the sidecar disagree with the graph that actually ran.
        //
        // --load tells the critical role whether the antagonist process is part of this run. glibc
        // resolves an unrecognised long option by
        // prefix, and only calls a prefix ambiguous when the candidates differ in
        // has_arg/flag/val. "load-core" and "load-sms" are identical in all three, so --load was
        // silently resolved to --load-core -- a required_argument option -- which then ate the
        // NEXT argv token as its value and handed it to std::stoi. With --load last on the line
        // that was harmless (no value to take, getopt just errored out), which is exactly why
        // plain distributed runs worked; add --show-camera after it and the critical role died
        // with "std::invalid_argument: stoi" before opening a single socket.
        // An exact match short-circuits glibc's prefix search, so this one line closes it.
        { "load", no_argument, nullptr, 0 },
        { "show-camera", no_argument, nullptr, 0 },
        { "show-depth", no_argument, nullptr, 0 },
        { "validate-only", no_argument, nullptr, 0 },
        { "pattern", required_argument, nullptr, 0 },
        { "gpu-target", required_argument, nullptr, 0 },
        { "host-id", required_argument, nullptr, 0 },
        { "device-uuid", required_argument, nullptr, 0 },
        { "ucxx-host", required_argument, nullptr, 0 },
        { "ucxx-port", required_argument, nullptr, 0 },
        { "ucxx-tag", required_argument, nullptr, 0 },
        { "frame-bytes", required_argument, nullptr, 0 },
        { 0, 0, nullptr, 0 },
    };

    // Reject getopt_long's unique-prefix abbreviations and every undeclared flag. Benchmark
    // commands are machine-generated contracts; accepting a prefix makes their meaning change when
    // a future option is added.
    for (int i = 1; i < argc; ++i) {
        const std::string token(argv[i]);
        if (token == "--") {
            if (i + 1 < argc) {
                std::cerr << "Unexpected positional argument: " << argv[i + 1] << std::endl;
                return EXIT_FAILURE;
            }
            break;
        }
        if (token.rfind("--", 0) == 0) {
            const size_t equals = token.find('=');
            const std::string name
                = token.substr(2, equals == std::string::npos ? std::string::npos : equals - 2);
            const struct option* exact = nullptr;
            for (const struct option* p = opts; p->name != nullptr; ++p) {
                if (name == p->name) {
                    exact = p;
                    break;
                }
            }
            if (!exact) {
                std::cerr << "Unknown option --" << name << std::endl;
                return EXIT_FAILURE;
            }
            if (exact->has_arg == required_argument && equals == std::string::npos) {
                if (i + 1 >= argc) {
                    std::cerr << "Missing value for --" << name << std::endl;
                    return EXIT_FAILURE;
                }
                ++i;
            }
        } else if (!token.empty() && token[0] == '-' && token != "-h") {
            std::cerr << "Unknown option " << token << std::endl;
            return EXIT_FAILURE;
        } else if (token != "-h") {
            std::cerr << "Unexpected positional argument: " << token << std::endl;
            return EXIT_FAILURE;
        }
    }
    opterr = 0;
    bool knobs_seen = false;
    while (true) {
        int idx = -1;
        const int c = getopt_long(argc, argv, "h", opts, &idx);
        if (c == -1) {
            break;
        }
        if (c == 'h') {
            std::cout << "Usage: " << argv[0]
                      << " --role critical|ai|camviz|depthviz [shared critical_path options]\n"
                      << "Use critical_path --help for shared capture/workload/provenance flags; "
                         "distributed-only controls are --ucxx-host, --ucxx-port, --ucxx-tag, "
                         "--metrics-file, --ai-metrics-file, --bayer-format, "
                         "--csi-pixel-format, and --frame-bytes.\n";
            return EXIT_SUCCESS;
        }
        if (c == '?' || idx < 0) {
            std::cerr << "Invalid command-line option near '"
                      << (optind > 0 ? argv[optind - 1] : "?") << "'" << std::endl;
            return EXIT_FAILURE;
        }
        const std::string name(opts[idx].name);
        const std::string arg(optarg ? optarg : "");
        try {
        if (name == "role") {
            cfg.role = arg;
        } else if (name == "hololink") {
            cfg.hololink_ip = arg;
        } else if (name == "skip-reset") {
            cfg.skip_reset = true;
        } else if (name == "ibv-name") {
            cfg.ibv_name = arg;
        } else if (name == "ibv-port") {
            const uint64_t port = determinism_lab::parse_uint64_exact(arg);
            if (port > 255) {
                throw std::out_of_range("expected 1..255");
            }
            cfg.ibv_port = static_cast<uint32_t>(port);
        } else if (name == "critical-kernel") {
            cfg.kernel = arg;
        } else if (name == "bodies") {
            cfg.bodies = determinism_lab::parse_int_exact(arg);
        } else if (name == "engine") {
            cfg.engine_path = arg;
        } else if (name == "engine-sha256") {
            cfg.engine_sha256 = arg;
        } else if (name == "ai-model") {
            cfg.ai_model = arg;
        } else if (name == "git-revision") {
            cfg.git_revision = arg;
        } else if (name == "git-dirty") {
            if (arg != "0" && arg != "1") {
                throw std::invalid_argument("expected 0 or 1");
            }
            cfg.git_dirty = arg == "1";
        } else if (name == "deployment-manifest-sha256") {
            cfg.deployment_manifest_sha256 = arg;
        } else if (name == "binary-sha256") {
            cfg.binary_sha256 = arg;
        } else if (name == "image-id") {
            cfg.image_id = arg;
        } else if (name == "cuda-mps-requested") {
            if (arg != "0" && arg != "1") {
                throw std::invalid_argument("expected 0 or 1");
            }
            cfg.cuda_mps_requested = arg == "1";
        } else if (name == "cuda-mps-active") {
            if (arg != "0" && arg != "1") {
                throw std::invalid_argument("expected 0 or 1");
            }
            cfg.cuda_mps_active = arg == "1";
        } else if (name == "ai-input-size") {
            cfg.ai_input_size = determinism_lab::parse_int_exact(arg);
        } else if (name == "frame-limit") {
            cfg.frame_limit = determinism_lab::parse_int64_exact(arg);
        } else if (name == "metrics-file") {
            cfg.metrics_file = arg;
        } else if (name == "show-camera") {
            cfg.show_camera = true;
        } else if (name == "show-depth") {
            cfg.show_depth = true;
        } else if (name == "validate-only") {
            cfg.validate_only = true;
        } else if (name == "metrics-dir") {
            cfg.metrics_dir = arg;
        } else if (name == "ai-metrics-file") {
            cfg.ai_metrics_file = arg;
        } else if (name == "source") {
            cfg.source = arg;
        } else if (name == "transport") {
            cfg.transport = arg;
        } else if (name == "expander-configuration") {
            cfg.expander_configuration = determinism_lab::parse_int_exact(arg);
        } else if (name == "bayer-format") {
            cfg.bayer_format = determinism_lab::parse_int_exact(arg);
        } else if (name == "csi-pixel-format") {
            cfg.pixel_format = determinism_lab::parse_int_exact(arg);
            cfg.pixel_format_explicit = true;
        } else if (name == "camera-mode") {
            cfg.camera_mode_index = determinism_lab::parse_int_exact(arg);
        } else if (name == "video-device") {
            cfg.video_device = arg;
        } else if (name == "video-width") {
            cfg.video_width = determinism_lab::parse_int_exact(arg);
        } else if (name == "video-height") {
            cfg.video_height = determinism_lab::parse_int_exact(arg);
        } else if (name == "video-format") {
            cfg.video_format = arg;
        } else if (name == "video-fps") {
            cfg.video_fps = determinism_lab::parse_float_exact(arg);
        } else if (name == "v4l2-endpoint-fingerprint-sha256") {
            cfg.v4l2_endpoint_fingerprint_sha256 = arg;
        } else if (name == "sim-transport") {
            cfg.sim_transport = arg;
        } else if (name == "sim-width") {
            cfg.sim_width = determinism_lab::parse_int_exact(arg);
        } else if (name == "sim-height") {
            cfg.sim_height = determinism_lab::parse_int_exact(arg);
        } else if (name == "sim-bytes") {
            cfg.sim_bytes = determinism_lab::parse_int64_exact(arg);
        } else if (name == "sim-fps") {
            cfg.sim_fps = determinism_lab::parse_double_exact(arg);
        } else if (name == "sim-port") {
            cfg.sim_port = determinism_lab::parse_int_exact(arg);
        } else if (name == "sim-chunk") {
            cfg.sim_chunk = determinism_lab::parse_int64_exact(arg);
        } else if (name == "static-engine") {
            cfg.dynamic_input_dims = false;
        } else if (name == "no-result-sync") {
            cfg.result_sync = false;
        } else if (name == "scheduler") {
            cfg.scheduler_mode = arg;
            if (arg == "greedy" || arg == "event_based") cfg.runtime_controls_explicit = true;
        } else if (name == "workers") {
            cfg.scheduler_workers = determinism_lab::parse_int_exact(arg);
        } else if (name == "greedy-recession-ms") {
            cfg.greedy_check_recession_ms = determinism_lab::parse_double_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "ebs-workers") {
            cfg.scheduler_workers = determinism_lab::parse_int_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "ebs-queue-stealing" || name == "ebs-postcheck-fastpath"
            || name == "ebs-log-perf-stats") {
            if (arg != "0" && arg != "1") throw std::invalid_argument("expected 0 or 1");
            const bool enabled = arg == "1";
            if (name == "ebs-queue-stealing") cfg.ebs_queue_stealing = enabled;
            if (name == "ebs-postcheck-fastpath") cfg.ebs_worker_postcheck_fastpath = enabled;
            if (name == "ebs-log-perf-stats") cfg.ebs_log_perf_stats = enabled;
            cfg.runtime_controls_explicit = true;
        } else if (name == "dispatcher-policy") {
            cfg.dispatcher_policy = arg;
            cfg.runtime_controls_explicit = true;
        } else if (name == "dispatcher-priority") {
            cfg.dispatcher_priority = determinism_lab::parse_int_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "dispatcher-cpu") {
            cfg.dispatcher_cpu = determinism_lab::parse_int_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-pool" || name == "ai-pool") {
            (name == "critical-pool" ? cfg.critical_pool : cfg.ai_pool) = arg;
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-policy" || name == "ai-policy") {
            (name == "critical-policy" ? cfg.critical_policy : cfg.ai_policy) = arg;
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-priority" || name == "ai-priority") {
            (name == "critical-priority" ? cfg.critical_priority : cfg.ai_priority)
                = determinism_lab::parse_int_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-cpus" || name == "ai-cpus") {
            (name == "critical-cpus" ? cfg.critical_cpus : cfg.ai_cpus) = arg;
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-runtime-us" || name == "ai-runtime-us") {
            (name == "critical-runtime-us" ? cfg.critical_runtime_us : cfg.ai_runtime_us)
                = determinism_lab::parse_uint64_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-deadline-us" || name == "ai-deadline-us") {
            (name == "critical-deadline-us" ? cfg.critical_deadline_us : cfg.ai_deadline_us)
                = determinism_lab::parse_uint64_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-period-us" || name == "ai-period-us") {
            (name == "critical-period-us" ? cfg.critical_period_us : cfg.ai_period_us)
                = determinism_lab::parse_uint64_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "pm-qos-latency-us") {
            cfg.pm_qos_latency_us = determinism_lab::parse_int_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-flow" || name == "ai-flow") {
            (name == "critical-flow" ? cfg.critical_flow : cfg.ai_flow) = arg;
            cfg.runtime_controls_explicit = true;
        } else if (name == "critical-flow-capacity" || name == "ai-flow-capacity") {
            (name == "critical-flow-capacity"
                    ? cfg.critical_flow_capacity : cfg.ai_flow_capacity)
                = determinism_lab::parse_int_exact(arg);
            cfg.runtime_controls_explicit = true;
        } else if (name == "ptp-monitor") {
            cfg.ptp_monitor = true;
        } else if (name == "latency-probe") {
            cfg.latency_probe = true;
        } else if (name == "log-level") {
            if (arg == "trace") {
                cfg.log_level = holoscan::LogLevel::TRACE;
            } else if (arg == "debug") {
                cfg.log_level = holoscan::LogLevel::DEBUG;
            } else if (arg == "info") {
                cfg.log_level = holoscan::LogLevel::INFO;
            } else if (arg == "warn") {
                cfg.log_level = holoscan::LogLevel::WARN;
            } else if (arg == "error") {
                cfg.log_level = holoscan::LogLevel::ERROR;
            } else {
                throw std::invalid_argument("expected trace|debug|info|warn|error");
            }
        } else if (name == "exposure") {
            cfg.exposure = determinism_lab::parse_int_exact(arg);
        } else if (name == "analog-gain") {
            cfg.analog_gain = determinism_lab::parse_int_exact(arg);
        } else if (name == "digital-gain") {
            cfg.digital_gain = determinism_lab::parse_int_exact(arg);
        } else if (name == "knobs") {
            if (knobs_seen) {
                throw std::invalid_argument("--knobs may be specified only once");
            }
            knobs_seen = true;
            cfg.knobs = arg;
        } else if (name == "critical-core") {
            cfg.knob_cfg.critical_core = determinism_lab::parse_int_exact(arg);
        } else if (name == "load-core") {
            cfg.knob_cfg.load_core = determinism_lab::parse_int_exact(arg);
        } else if (name == "dispatcher-core") {
            cfg.knob_cfg.dispatcher_core = determinism_lab::parse_int_exact(arg);
        } else if (name == "critical-sms") {
            cfg.knob_cfg.critical_sms = determinism_lab::parse_int_exact(arg);
        } else if (name == "load-sms") {
            cfg.knob_cfg.load_sms = determinism_lab::parse_int_exact(arg);
        } else if (name == "load") {
            cfg.enable_load = true;
        } else if (name == "pattern") {
            if (arg == "off" || arg == "none") {
                cfg.pattern_set = false;
            } else {
                cfg.pattern = determinism_lab::parse_int_exact(arg);
                cfg.pattern_set = true;
            }
        } else if (name == "gpu-target") {
            if (arg != "igpu" && arg != "dgpu" && arg != "auto") {
                throw std::invalid_argument("expected igpu|dgpu|auto");
            }
            cfg.expected_gpu_target = arg;
        } else if (name == "host-id") {
            cfg.host_id = determinism_lab::parse_int64_exact(arg);
        } else if (name == "device-uuid") {
            cfg.device_uuid = arg;
        } else if (name == "ucxx-host") {
            cfg.ucxx_host = arg;
        } else if (name == "ucxx-port") {
            cfg.ucxx_port = determinism_lab::parse_int_exact(arg);
        } else if (name == "ucxx-tag") {
            cfg.ucxx_tag = determinism_lab::parse_uint64_exact(arg);
        } else if (name == "frame-bytes") {
            cfg.frame_bytes = determinism_lab::parse_int_exact(arg);
        }
        } catch (const std::exception& e) {
            std::cerr << "Invalid value for --" << name << ": " << e.what() << std::endl;
            return EXIT_FAILURE;
        }
    }

    if (optind < argc) {
        std::cerr << "Unexpected positional argument: " << argv[optind] << std::endl;
        return EXIT_FAILURE;
    }

    if (cfg.role != "critical" && cfg.role != "ai" && cfg.role != "camviz"
        && cfg.role != "depthviz") {
        std::cerr << "unknown --role '" << cfg.role
                  << "' (expected: critical | ai | camviz | depthviz)" << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.source != "roce" && cfg.source != "linux" && cfg.source != "v4l2"
        && cfg.source != "sim") {
        std::cerr << "Invalid --source " << cfg.source << " (expected roce|linux|v4l2|sim)"
                  << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.transport != "auto" && cfg.transport != "roce" && cfg.transport != "sockets"
        && cfg.transport != "coe" && cfg.transport != "v4l2" && cfg.transport != "sim") {
        std::cerr << "Invalid --transport " << cfg.transport
                  << " (expected auto|roce|sockets|coe|v4l2|sim)" << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.source == "v4l2" || cfg.source == "sim") {
        if (cfg.transport != "auto" && cfg.transport != cfg.source) {
            std::cerr << "--source " << cfg.source << " conflicts with --transport "
                      << cfg.transport << std::endl;
            return EXIT_FAILURE;
        }
        cfg.transport = cfg.source;
    } else if (cfg.source == "linux") {
        if (cfg.transport != "auto" && cfg.transport != "sockets") {
            std::cerr << "--source linux conflicts with --transport " << cfg.transport << std::endl;
            return EXIT_FAILURE;
        }
        cfg.transport = "sockets";
    } else if (cfg.transport == "v4l2" || cfg.transport == "sim") {
        std::cerr << "--source roce conflicts with --transport " << cfg.transport << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.sim_transport != "memory" && cfg.sim_transport != "pcie"
        && cfg.sim_transport != "udp" && cfg.sim_transport != "tcp") {
        std::cerr << "Invalid --sim-transport " << cfg.sim_transport
                  << " (expected memory|pcie|udp|tcp)" << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.kernel != "off" && cfg.kernel != "roi" && cfg.kernel != "nbody") {
        std::cerr << "Invalid --critical-kernel " << cfg.kernel << " (expected off|roi|nbody)"
                  << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.frame_limit < 0 || cfg.bodies <= 0 || cfg.ai_input_size < 294
        || cfg.ai_input_size % 14 != 0 || cfg.video_width <= 0 || cfg.video_height <= 0
        || !std::isfinite(cfg.video_fps) || cfg.video_fps <= 0.0F || cfg.sim_width <= 0
        || cfg.sim_height <= 0 || cfg.sim_bytes < 0 || !std::isfinite(cfg.sim_fps)
        || cfg.sim_fps <= 0.0 || cfg.sim_chunk < 0 || cfg.sim_port < 1
        || cfg.sim_port > 65535 || cfg.ucxx_port < 1 || cfg.ucxx_port > 65532
        || cfg.frame_bytes <= 0 || cfg.camera_mode_index < 0 || cfg.camera_mode_index > 2
        || cfg.scheduler_workers <= 0 || cfg.scheduler_workers > 256
        || cfg.host_id <= 0 || cfg.host_id > 255
        || (cfg.scheduler_mode != "busypoll" && cfg.scheduler_mode != "simple"
            && cfg.scheduler_mode != "greedy" && cfg.scheduler_mode != "event_based")) {
        std::cerr << "Invalid capture/workload/scheduler configuration" << std::endl;
        return EXIT_FAILURE;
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
    if (!valid_pool(cfg.critical_pool) || !valid_pool(cfg.ai_pool)
        || !valid_policy(cfg.critical_policy) || !valid_policy(cfg.ai_policy)
        || (cfg.dispatcher_policy != "other" && cfg.dispatcher_policy != "fifo"
            && cfg.dispatcher_policy != "rr")
        || !valid_flow(cfg.critical_flow) || !valid_flow(cfg.ai_flow)
        || cfg.critical_flow_capacity < 1 || cfg.critical_flow_capacity > 64
        || cfg.ai_flow_capacity < 1 || cfg.ai_flow_capacity > 64
        || (cfg.critical_flow == "keep_latest" && cfg.critical_flow_capacity != 1)
        || (cfg.ai_flow == "keep_latest" && cfg.ai_flow_capacity != 1)
        || cfg.pm_qos_latency_us < -1 || cfg.pm_qos_latency_us > 1000000
        || cfg.dispatcher_cpu < -1 || !std::isfinite(cfg.greedy_check_recession_ms)
        || cfg.greedy_check_recession_ms < 0 || cfg.greedy_check_recession_ms > 60000) {
        std::cerr << "Invalid structured scheduling or branch-flow configuration" << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.source == "roce"
        && (!determinism_lab::valid_ipv4_address(cfg.hololink_ip)
            || cfg.expander_configuration < 0 || cfg.expander_configuration > 7)) {
        std::cerr << "HSB source requires explicit --hololink=<IPv4> and "
                     "--expander-configuration=0..7 from discovery/registry"
                  << std::endl;
        return EXIT_FAILURE;
    }
    if ((cfg.pattern_set && (cfg.pattern < 0 || cfg.pattern > 255)) || cfg.ibv_port == 0
        || cfg.ibv_port > 255
        || (cfg.exposure != -1 && (cfg.exposure < 12 || cfg.exposure > 65535))
        || cfg.analog_gain < -1 || cfg.analog_gain > 65535
        || (cfg.digital_gain != -1 && cfg.digital_gain != 0 && cfg.digital_gain != 1
            && cfg.digital_gain != 2 && cfg.digital_gain != 4 && cfg.digital_gain != 8
            && cfg.digital_gain != 16 && cfg.digital_gain != 32 && cfg.digital_gain != 64)
        || cfg.bayer_format < 0 || cfg.bayer_format > 3 || cfg.pixel_format < 0
        || cfg.pixel_format > 2) {
        std::cerr << "Invalid sensor or pixel-format configuration" << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.source != "v4l2" && cfg.source != "sim") {
        const int mode_pixel_format = cfg.camera_mode_index == 2 ? 2 : 1;
        if (cfg.pixel_format_explicit && cfg.pixel_format != mode_pixel_format) {
            std::cerr << "--csi-pixel-format conflicts with the selected IMX274 camera mode"
                      << std::endl;
            return EXIT_FAILURE;
        }
        cfg.pixel_format = mode_pixel_format;
    }
    try {
        (void)determinism_lab::resolve_synthetic_geometry(
            cfg.sim_width, cfg.sim_height, cfg.sim_bytes);
    } catch (const std::exception& e) {
        std::cerr << "Invalid synthetic geometry: " << e.what() << std::endl;
        return EXIT_FAILURE;
    }
    if (static_cast<int64_t>(cfg.video_width) * cfg.video_height * 4
        > determinism_lab::kMaxSyntheticFrameBytes) {
        std::cerr << "V4L2 frame exceeds the 32-bit distributed transport limit" << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.source == "v4l2" && !determinism_lab::valid_v4l2_fourcc(cfg.video_format)) {
        std::cerr << "Invalid --video-format " << cfg.video_format
                  << " (expected one to four alphanumeric FOURCC characters)" << std::endl;
        return EXIT_FAILURE;
    }
    if ((cfg.source == "v4l2") != valid_lower_sha256(
            cfg.v4l2_endpoint_fingerprint_sha256)) {
        std::cerr << "V4L2 requires one endpoint fingerprint and other sources forbid it"
                  << std::endl;
        return EXIT_FAILURE;
    }
    try {
        determinism_lab::validate_cuda_mps_runtime(
            cfg.cuda_mps_requested, cfg.cuda_mps_active, cfg.validate_only);
    } catch (const std::exception& e) {
        std::cerr << "Invalid CUDA MPS provenance: " << e.what() << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.ptp_monitor || cfg.latency_probe) {
        std::cerr << "--ptp-monitor and --latency-probe are not implemented in distributed mode; "
                     "refusing to silently ignore them"
                  << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.role == "critical" && cfg.show_depth && !cfg.enable_load) {
        std::cerr << "--show-depth requires --load" << std::endl;
        return EXIT_FAILURE;
    }
    if ((cfg.role == "camviz" || cfg.role == "depthviz") && !cfg.knobs.empty()
        && cfg.knobs != "none") {
        std::cerr << "--knobs applies only to critical/ai roles" << std::endl;
        return EXIT_FAILURE;
    }

    // Parse exact comma-separated knob tokens. Substring matching made values such as `not-k1`
    // activate K1 and let K4 appear in sidecars despite having no implementation.
    {
        std::stringstream tokens(cfg.knobs);
        std::string token;
        bool saw_none = false;
        while (std::getline(tokens, token, ',')) {
            if (token.empty()) {
                continue;
            }
            if (token == "none") {
                saw_none = true;
            } else if (token == "k1") {
                cfg.knob_cfg.k1_rt = true;
            } else if (token == "k2") {
                cfg.knob_cfg.k2_threads = true;
            } else if (token == "k3") {
                cfg.knob_cfg.k3_greenctx = true;
            } else if (token == "k4") {
                std::cerr << "K4 is not implemented; refusing to label it active" << std::endl;
                return EXIT_FAILURE;
            } else {
                std::cerr << "Unknown knob '" << token << "' (expected k1|k2|k3)" << std::endl;
                return EXIT_FAILURE;
            }
        }
        if (saw_none && (cfg.knob_cfg.k1_rt || cfg.knob_cfg.k2_threads
                            || cfg.knob_cfg.k3_greenctx)) {
            std::cerr << "--knobs=none cannot be combined with active knobs" << std::endl;
            return EXIT_FAILURE;
        }
        struct utsname un {};
        cfg.knob_cfg.have_rt_kernel = (uname(&un) == 0)
            && (std::string(un.version).find("PREEMPT_RT") != std::string::npos);
        // Each process validates only the operator role it actually owns. The critical process
        // still validates a requested remote AI CPU to fail before publishing the run sidecar;
        // the AI process validates that same CPU again against its own container cpuset.
        cfg.knob_cfg.use_critical_core = cfg.role == "critical";
        // The critical role publishes the run manifest, so it must validate the remote load-core
        // claim before publication when --load is requested. The AI process validates the same
        // core again against its own container/cpuset before building its worker pool.
        cfg.knob_cfg.use_load_core = cfg.role == "ai"
            || (cfg.role == "critical" && cfg.enable_load);
        cfg.knob_cfg.use_dispatcher_core = cfg.role == "critical" || cfg.role == "ai";
        cfg.knob_cfg.scheduler_workers = cfg.scheduler_workers;
        cfg.knob_cfg.greedy_check_recession_ms = cfg.greedy_check_recession_ms;
        cfg.knob_cfg.scheduler = cfg.scheduler_mode == "greedy"
            ? determinism_lab::RuntimeScheduler::kGreedy
            : determinism_lab::RuntimeScheduler::kEventBased;
        cfg.knob_cfg.ebs_queue_stealing
            = cfg.scheduler_mode == "simple" ? false : cfg.ebs_queue_stealing;
        cfg.knob_cfg.ebs_worker_postcheck_fastpath
            = cfg.scheduler_mode == "simple" ? false : cfg.ebs_worker_postcheck_fastpath;
        cfg.knob_cfg.ebs_log_perf_stats = cfg.ebs_log_perf_stats;
        if (cfg.runtime_controls_explicit) {
            if (cfg.knob_cfg.k1_rt || cfg.knob_cfg.k2_threads) {
                std::cerr << "legacy k1/k2 cannot be combined with fine-grained runtime controls"
                          << std::endl;
                return EXIT_FAILURE;
            }
            cfg.knob_cfg.dispatcher_policy
                = determinism_lab::parse_thread_policy(cfg.dispatcher_policy);
            cfg.knob_cfg.dispatcher_priority = static_cast<uint32_t>(cfg.dispatcher_priority);
            cfg.knob_cfg.configured_dispatcher_core = cfg.dispatcher_cpu;
            cfg.knob_cfg.critical_role.dedicated_pool = cfg.critical_pool == "dedicated";
            cfg.knob_cfg.critical_role.policy
                = determinism_lab::parse_thread_policy(cfg.critical_policy);
            cfg.knob_cfg.critical_role.priority = static_cast<uint32_t>(cfg.critical_priority);
            cfg.knob_cfg.critical_role.cpus = determinism_lab::parse_cpu_set(cfg.critical_cpus);
            cfg.knob_cfg.critical_role.deadline = { cfg.critical_runtime_us,
                cfg.critical_deadline_us, cfg.critical_period_us };
            cfg.knob_cfg.load_role.dedicated_pool = cfg.ai_pool == "dedicated";
            cfg.knob_cfg.load_role.policy = determinism_lab::parse_thread_policy(cfg.ai_policy);
            cfg.knob_cfg.load_role.priority = static_cast<uint32_t>(cfg.ai_priority);
            cfg.knob_cfg.load_role.cpus = determinism_lab::parse_cpu_set(cfg.ai_cpus);
            cfg.knob_cfg.load_role.deadline
                = { cfg.ai_runtime_us, cfg.ai_deadline_us, cfg.ai_period_us };
            cfg.knob_cfg.pm_qos_latency_us = cfg.pm_qos_latency_us;
            cfg.knob_cfg.critical_flow = cfg.critical_flow;
            cfg.knob_cfg.critical_flow_capacity = cfg.critical_flow_capacity;
            cfg.knob_cfg.load_flow = cfg.ai_flow;
            cfg.knob_cfg.load_flow_capacity = cfg.ai_flow_capacity;
        } else {
            if (cfg.knob_cfg.k1_rt) {
                cfg.knob_cfg.dispatcher_policy
                    = determinism_lab::ThreadSchedulingPolicy::kFifo;
                cfg.knob_cfg.dispatcher_priority = 80;
                cfg.knob_cfg.configured_dispatcher_core = cfg.knob_cfg.dispatcher_core;
                cfg.knob_cfg.critical_role.dedicated_pool = true;
                cfg.knob_cfg.critical_role.policy
                    = determinism_lab::ThreadSchedulingPolicy::kFifo;
                cfg.knob_cfg.critical_role.priority = 80;
                cfg.knob_cfg.pm_qos_latency_us = 0;
            }
            if (cfg.knob_cfg.k2_threads) {
                cfg.knob_cfg.critical_role.dedicated_pool = true;
                cfg.knob_cfg.critical_role.cpus
                    = { static_cast<uint32_t>(cfg.knob_cfg.critical_core) };
                cfg.knob_cfg.load_role.dedicated_pool = true;
                cfg.knob_cfg.load_role.cpus
                    = { static_cast<uint32_t>(cfg.knob_cfg.load_core) };
            }
        }
        try {
            determinism_lab::validate_knob_config(cfg.knob_cfg);
        } catch (const std::exception& e) {
            std::cerr << "knobs: " << e.what() << std::endl;
            return EXIT_FAILURE;
        }
    }
    const determinism_lab::GpuIdentity gpu_identity = determinism_lab::probe_gpu_identity();
    cfg.gpu_target = gpu_identity.target;
    cfg.gpu_uuid = gpu_identity.uuid;
    cfg.gpu_name = gpu_identity.name;
    cfg.cuda_driver_version = gpu_identity.driver_version;
    const int64_t expected_gpu = cfg.expected_gpu_target == "igpu"
        ? determinism_lab::kGpuIntegrated
        : cfg.expected_gpu_target == "dgpu" ? determinism_lab::kGpuDiscrete
                                              : determinism_lab::kGpuUnknown;
    if (cfg.gpu_target == determinism_lab::kGpuUnknown
        || (expected_gpu != determinism_lab::kGpuUnknown && cfg.gpu_target != expected_gpu)) {
        std::cerr << "GPU probe did not match --gpu-target=" << cfg.expected_gpu_target
                  << "; refusing to label the run with a guessed device class" << std::endl;
        return EXIT_FAILURE;
    }
    holoscan::set_log_level(cfg.log_level);
    if (cfg.role == "ai" || (cfg.role == "critical" && cfg.enable_load)) {
        std::ifstream engine_probe(cfg.engine_path, std::ios::binary);
        if (!engine_probe.good()) {
            std::cerr << "AI workload cannot start: no TensorRT engine at " << cfg.engine_path
                      << ". Engines are GPU-architecture specific." << std::endl;
            return EXIT_FAILURE;
        }
    }
    const bool role_runs_ai = cfg.role == "ai" || cfg.enable_load;
    if ((role_runs_ai && !valid_ai_model(cfg.ai_model))
        || (!role_runs_ai && !cfg.ai_model.empty())) {
        std::cerr << "--ai-model must be DA3-SMALL or DA3-BASE for an AI/load role, and must "
                     "be omitted otherwise"
                  << std::endl;
        return EXIT_FAILURE;
    }
    const bool valid_engine_hash = valid_sha256(cfg.engine_sha256);
    if (cfg.role == "critical" && !cfg.metrics_dir.empty()
        && (!valid_device_uuid(cfg.device_uuid) || !valid_image_id(cfg.image_id)
            || !valid_sha256(cfg.binary_sha256) || !valid_git_revision(cfg.git_revision)
            || !valid_sha256(cfg.deployment_manifest_sha256)
            || (cfg.enable_load && !valid_engine_hash))) {
        std::cerr << "Metrics recording requires --device-uuid, an immutable "
                     "--image-id=sha256:<64 hex>, a 40-hex --git-revision, "
                     "--deployment-manifest-sha256, --binary-sha256, and a valid "
                     "--engine-sha256 and --ai-model for load runs"
                  << std::endl;
        return EXIT_FAILURE;
    }
    if (cfg.validate_only) {
        std::cout << "critical_path_distributed: configuration preflight passed" << std::endl;
        return EXIT_SUCCESS;
    }
    try {
    if (cfg.role == "critical" || cfg.role == "ai") {
        determinism_lab::apply_dispatcher_env(cfg.knob_cfg);
        determinism_lab::apply_pm_qos(cfg.knob_cfg);
        determinism_lab::apply_branch_flow_environment(cfg.knob_cfg);
    }
    if (cfg.role == "ai") {
        auto app = holoscan::make_application<AiApp>(cfg);
        determinism_lab::configure_scheduler(*app, cfg.knob_cfg);
        app->run();
    } else if (cfg.role == "camviz") {
        auto app = holoscan::make_application<CamVizApp>(cfg);
        determinism_lab::configure_scheduler(*app, cfg.knob_cfg);
        app->run();
    } else if (cfg.role == "depthviz") {
        auto app = holoscan::make_application<DepthVizApp>(cfg);
        determinism_lab::configure_scheduler(*app, cfg.knob_cfg);
        app->run();
    } else if (cfg.role == "critical") {
        // Everything the capture layer needs. The sensor-bridge fields stay null on the webcam
        // path, where no bridge is brought up at all.
        determinism_lab::CaptureConfig capture_cfg;
        // `--source` here predates `--transport` in critical_path and names the same thing
        // in older words. Map rather than rename, because run_app.sh and the dashboard both pass
        // --source and a flag rename is a bigger change than this refactor should carry.
        //
        //   roce  -> AUTO, not "roce"       linux -> sockets
        //   v4l2  -> USB webcam             anything else (auto, coe) passes straight through
        //
        // "roce" has to become "auto", and getting that wrong broke the Mini immediately:
        //     transport 'roce' is not in this build; available: v4l2, sockets, coe
        // run_app.sh passes --source roce on every sensor-bridge host, and the old code read it as
        // "use RDMA if this build has it", silently falling through to LinuxReceiverOp where it
        // did not. So the flag never meant RDMA specifically -- it meant "the sensor bridge, by
        // whatever route this machine has". That is exactly what auto resolves, and it checks the
        // NIC is actually present rather than merely compiled in.
        capture_cfg.transport = cfg.transport;
        capture_cfg.video_device = cfg.video_device;
        capture_cfg.video_width = cfg.video_width;
        capture_cfg.video_height = cfg.video_height;
        capture_cfg.video_fps = cfg.video_fps;
        capture_cfg.video_format = cfg.video_format;
        capture_cfg.ibv_name = cfg.ibv_name;
        capture_cfg.ibv_port = cfg.ibv_port;
        capture_cfg.camera_mode = cfg.camera_mode_index;
        capture_cfg.sim_transport = cfg.sim_transport;
        capture_cfg.sim_width = cfg.sim_width;
        capture_cfg.sim_height = cfg.sim_height;
        capture_cfg.sim_bytes = cfg.sim_bytes;
        capture_cfg.sim_fps = cfg.sim_fps;
        capture_cfg.sim_port = cfg.sim_port;
        capture_cfg.sim_chunk = cfg.sim_chunk;

        // Resolve availability/auto-selection before touching the bridge so an unsupported
        // transport fails quickly rather than after a reset/PTP convergence cycle.
        const int64_t preflight_source_code
            = determinism_lab::make_capture_source(capture_cfg)->source_code();

        const bool needs_bridge
            = (capture_cfg.transport != "v4l2") && (capture_cfg.transport != "sim");
        bool ptp_locked = false;
        bool ptp_warm_start = false;
        int64_t ptp_offset_ns = 0;
#ifndef HAVE_HOLOLINK
        if (needs_bridge) {
            std::cerr << "critical_path_distributed was built without the HSB front-end; use "
                         "--source v4l2, or --source sim if nothing is attached"
                      << std::endl;
            return EXIT_FAILURE;
        }
#else
        // Outlives the app, which holds raw pointers into it through CaptureConfig.
        //
        // This is the shared bring-up, not a second copy. The copy that used to live inside
        // CriticalApp::compose_hsb() never received the fix that FPGA_PTP_OFM == 0 means "no PTP
        // at all" rather than "locked to within 0 ns", so this topology would start against a
        // free-running bridge and report photon->memory computed from a counter.
        std::unique_ptr<determinism_lab::BridgeSession> bridge;
        if (needs_bridge) {
            determinism_lab::BridgeOptions bridge_opts;
            bridge_opts.hololink_ip = cfg.hololink_ip;
            bridge_opts.expander_configuration = cfg.expander_configuration;
            bridge_opts.camera_mode = cfg.camera_mode_index;
            bridge_opts.skip_reset = cfg.skip_reset;
            bridge_opts.pattern = cfg.pattern_set ? cfg.pattern : -1;
            bridge_opts.exposure = cfg.exposure;
            bridge_opts.analog_gain = cfg.analog_gain;
            bridge_opts.digital_gain = cfg.digital_gain;
            bridge = determinism_lab::bring_up_bridge(bridge_opts);
            ptp_locked = bridge->ptp_locked();
            ptp_warm_start = bridge->warm_start();
            ptp_offset_ns = bridge->ptp_offset_ns();

            capture_cfg.cuda_context = bridge->cuda_context();
            capture_cfg.cuda_device_ordinal = bridge->cuda_device_ordinal();
            capture_cfg.channel = bridge->channel();
            capture_cfg.camera = bridge->camera();
        }
#endif

        auto manifest_source = determinism_lab::make_capture_source(capture_cfg);
        const int64_t source_code = manifest_source->source_code();
        if (source_code != preflight_source_code) {
            throw std::runtime_error("capture selection changed during startup; refusing to write "
                                     "an ambiguous run sidecar");
        }
        const std::string effective_source = determinism_lab::source_family_name(source_code);
        const std::string effective_transport = determinism_lab::source_transport_name(source_code);
        const int effective_width = manifest_source->frame_width();
        const int effective_height = manifest_source->frame_height();
        if (effective_source == "unknown" || effective_transport == "unknown"
            || effective_width <= 0 || effective_height <= 0) {
            throw std::runtime_error("capture source did not report a valid effective configuration");
        }

        determinism_lab::PreparedRunSidecar prepared_sidecar;
        if (!cfg.metrics_dir.empty() && cfg.metrics_file.empty()) {
            int64_t effective_knobs = 0;
            if (cfg.enable_load) {
                effective_knobs |= determinism_lab::kKnobLoad;
            }
            if (cfg.knob_cfg.k1_rt) {
                effective_knobs |= determinism_lab::kKnobK1;
            }
            if (cfg.knob_cfg.k2_threads) {
                effective_knobs |= determinism_lab::kKnobK2;
            }
            if (cfg.knob_cfg.k3_greenctx) {
                effective_knobs |= determinism_lab::kKnobK3;
            }

            determinism_lab::RunDescription run;
            run.application_id = "critical-path-distributed";
            run.host_id = cfg.host_id;
            run.device_uuid = cfg.device_uuid;
            run.source = source_code;
            run.gpu_target = cfg.gpu_target;
            run.knobs = effective_knobs;
            run.load = cfg.enable_load;
            run.show_camera = cfg.show_camera;
            run.show_depth = cfg.show_depth;
            run.distributed = true;
            run.camera_mode = cfg.camera_mode_index;
            run.frame_limit = cfg.frame_limit;
            run.kernel = cfg.kernel;
            run.bodies = cfg.bodies;
            run.ai_input_size = cfg.ai_input_size;
            run.topology = "distributed";
            run.requested_source = cfg.source;
            run.effective_source = effective_source;
            run.transport = effective_transport;
            run.sim_transport = effective_source == "sim" ? cfg.sim_transport : "";
            run.video_format = effective_source == "v4l2" ? cfg.video_format : "";
            run.v4l2_endpoint_fingerprint_sha256 = effective_source == "v4l2"
                ? cfg.v4l2_endpoint_fingerprint_sha256 : "";
            run.width = effective_width;
            run.height = effective_height;
            run.fps = cfg.effective_fps();
            run.deadline_ms = 1000.0 / run.fps;
            run.sim_chunk = effective_source == "sim"
                ? determinism_lab::effective_sim_chunk_bytes(cfg.sim_transport,
                      static_cast<int64_t>(effective_width) * effective_height * 4, cfg.sim_chunk)
                : 0;
            run.pattern_enabled = effective_source == "hsb" && cfg.pattern_set;
            run.pattern = cfg.pattern;
            run.exposure = effective_source == "hsb" ? cfg.exposure : -1;
            run.analog_gain = effective_source == "hsb" ? cfg.analog_gain : -1;
            run.digital_gain = effective_source == "hsb" ? cfg.digital_gain : -1;
            run.ptp_locked = ptp_locked;
            run.ptp_warm_start = ptp_warm_start;
            run.ptp_offset_ns = ptp_offset_ns;
            run.dynamic_input_dims = cfg.dynamic_input_dims;
            run.result_sync = cfg.result_sync;
            run.scheduler = cfg.scheduler_mode;
            run.workers = cfg.scheduler_workers;
            if (cfg.runtime_controls_explicit) {
                run.scheduling_requested_json = determinism_lab::scheduling_json(cfg.knob_cfg);
                run.scheduling_effective_json = run.scheduling_requested_json;
                run.runtime_attestation_status = "pending";
            }
            run.knobs_requested = cfg.knobs == "none" ? "" : cfg.knobs;
            run.knobs_effective = effective_knobs;
            run.critical_sms
                = cfg.knob_cfg.k3_greenctx ? cfg.knob_cfg.critical_sms : 0;
            run.load_sms = cfg.knob_cfg.k3_greenctx ? cfg.knob_cfg.load_sms : 0;
            run.cuda_mps_requested = cfg.cuda_mps_requested;
            run.cuda_mps_active = cfg.cuda_mps_active;
            run.engine_path = cfg.enable_load ? cfg.engine_path : "";
            run.engine_sha256 = cfg.enable_load ? cfg.engine_sha256 : "";
            run.ai_model = cfg.enable_load ? cfg.ai_model : "";
            run.git_revision = cfg.git_revision;
            run.git_dirty = cfg.git_dirty;
            run.deployment_manifest_sha256 = cfg.deployment_manifest_sha256;
            run.binary_sha256 = cfg.binary_sha256;
            run.image_id = cfg.image_id;
            run.gpu_uuid = cfg.gpu_uuid;
            run.gpu_name = cfg.gpu_name;
            run.cuda_driver_version = cfg.cuda_driver_version;
            {
                struct utsname manifest_un {};
                run.kernel_release
                    = uname(&manifest_un) == 0 ? manifest_un.release : std::string("unknown");
            }
            prepared_sidecar = determinism_lab::prepare_run_sidecar(cfg.metrics_dir, run);
            cfg.metrics_file = prepared_sidecar.metrics_file;
        }

        auto app = holoscan::make_application<CriticalApp>(cfg, capture_cfg);
        app->enable_metadata(true);
        // The measured role, so this matters most: without it this build ran the default greedy
        // scheduler while critical_path ran the busy-poll EventBasedScheduler, and the two
        // topologies' numbers were being compared as though the apparatus were identical.
        determinism_lab::configure_scheduler(*app, cfg.knob_cfg);
        // K1/K2 resources are created during composition. Only publish a manifest claiming those
        // knobs after every requested thread-pool attachment has been constructed successfully.
        app->compose_graph();
        determinism_lab::publish_run_sidecar(prepared_sidecar);
        app->run();
    } else {
        std::cerr << "unknown --role '" << cfg.role
                  << "' (expected: critical | ai | camviz | depthviz)" << std::endl;
        return EXIT_FAILURE;
    }
    } catch (const std::exception& e) {
        std::cerr << e.what() << std::endl;
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
