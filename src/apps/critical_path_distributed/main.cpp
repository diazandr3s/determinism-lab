/*
 * critical_path_distributed: the SAME measured pipeline as critical_path, split across processes.
 *
 * Named for what it is rather than for how the processes talk to each other -- it was
 * `critical_path_distributed` until 2026-07-29, which named the transport, an implementation detail that
 * could change without changing anything a reader cares about.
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
 * synchronously on the critical scheduler. See docs/findings/distributed_ucx_findings.md.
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

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <iostream>
#include <memory>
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
#include "common/platform_probe.hpp"
#include "common/run_sidecar.hpp"
#include "knobs/knobs.hpp"
#include "operators/ai_benchmark/ai_benchmark.hpp"
#include "operators/arrival_stamp/arrival_stamp.hpp"
#include "operators/prep_stamp/prep_stamp.hpp"
#include "operators/depth_colorize/depth_colorize.hpp"
#include "operators/gpu_load/null_sink.hpp"
#include "operators/instrumentation/instrumentation.hpp"
#include "operators/nbody/nbody.hpp"
#include "operators/roi_reduce/roi_reduce.hpp"

namespace {

struct Config {
    std::string role = "critical"; // critical | ai | camviz | depthviz
    // Front-end. "roce" = HSB/IMX274 (T7000, Mini). "v4l2" = USB webcam (DGX Spark), which has
    // no HSB, no PTP and no Bayer stage -- so it has no photon->memory measurement either, and
    // its frame preparation is a format conversion rather than a demosaic.
    // "sim" = synthetic frames, for a machine with neither a bridge nor a camera.
    std::string source = "roce";
    std::string video_device = "/dev/video0";
    int32_t video_width = 1920;
    int32_t video_height = 1080;
    std::string video_format = "MJPG";
    float video_fps = 30.0F;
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
    std::string hololink_ip = "192.168.0.3";
    bool skip_reset = false;
    std::string ibv_name = "roceP4p3s0f1";
    uint32_t ibv_port = 1;
    int32_t expander_configuration = 1;
    int64_t frame_limit = 0;
    int camera_mode_index = 0;
    std::string kernel = "roi"; // off | roi | nbody
    int32_t bodies = 65536;
    std::string engine_path = "/work/models/da3_DA3-BASE_dgpu.engine";
    int32_t ai_input_size = 714;
    std::string metrics_file;
    // Same convention as critical_path so the dashboard can discover these runs: given a
    // directory, write <dir>/run_<ts>_host<N>.bin plus a .json sidecar describing the config.
    std::string metrics_dir;
    std::string ai_metrics_file;
    std::string knobs; // comma list: k1,k2,k3
    determinism_lab::KnobConfig knob_cfg;
    int64_t host_id = 1;
    int32_t camera_mode_for_sidecar = 0;

    // Viz roles are opt-in per stream: the sender only exists if the corresponding viewer was
    // requested, so an unused viewer costs the producer nothing.
    bool show_camera = false;
    bool show_depth = false;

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

    int wire_bytes() const
    {
        if (source == "sim") {
            // The SAME geometry resolution the source itself does, so the receive buffer matches
            // what actually arrives. Getting this wrong is not subtle -- UcxxReceiverOp fails
            // every receive with "Message truncated" -- but it is silent until the first frame,
            // which is why the rule lives in one function that both sides call.
            int w = sim_width, h = sim_height;
            determinism_lab::resolve_sim_geometry(sim_bytes, w, h);
            return w * h * 4; // RGBA8888
        }
        return source == "v4l2" ? video_width * video_height * 4 : frame_bytes;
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
        auto capture = determinism_lab::make_capture_source(cap_cfg);
        const auto graph = capture->compose(*this);
        std::cout << "capture: " << capture->description() << std::endl;

        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp");
        std::shared_ptr<Operator> critical_op = make_kernel(crit_stream);
        auto instrumentation = make_operator<determinism_lab::InstrumentationOp>("instrumentation",
            Arg("record_capacity", int64_t { 4096 }), Arg("print_every", int64_t { 60 }),
            Arg("metrics_file", cfg_.metrics_file));

        add_flow(graph.prepared, prep_stamp, { { graph.prepared_port, "input" } });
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
            Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port),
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
                Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port + 1),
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
        wl_cfg.frame_width = 3840;
        wl_cfg.frame_height = 2160;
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
        wl_cfg.dynamic_input_dims = true;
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
                Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port + 2),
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

        add_flow(ucxx_receiver, ai_stamp, { { "out", "input" } });
        add_flow(ai_stamp, wl.entry, { { "output", wl.entry_port } });
        add_flow(inference, ai_bench, { { wl.result_port, "input" } });
        if (depth_sender) {
            add_flow(inference, depth_sender, { { wl.result_port, "in" } });
        }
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
        { "role", required_argument, nullptr, 0 },
        { "hololink", required_argument, nullptr, 0 },
        { "skip-reset", no_argument, nullptr, 0 },
        { "ibv-name", required_argument, nullptr, 0 },
        { "critical-kernel", required_argument, nullptr, 0 },
        { "bodies", required_argument, nullptr, 0 },
        { "engine", required_argument, nullptr, 0 },
        { "ai-input-size", required_argument, nullptr, 0 },
        { "frame-limit", required_argument, nullptr, 0 },
        { "metrics-file", required_argument, nullptr, 0 },
        { "metrics-dir", required_argument, nullptr, 0 },
        { "ai-metrics-file", required_argument, nullptr, 0 },
        { "source", required_argument, nullptr, 0 },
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
        // Accepted and ignored: run_app.sh passes the single-process build's flags to both
        // topologies. "getopt already tolerates unknown ones" is NOT true for --load, and
        // assuming it was cost a hard launch failure -- these must be declared, not left to
        // chance.
        //
        // --load is meaningless here (the antagonist is its own process, started by run_app.sh)
        // but it MUST still appear in this table. glibc resolves an unrecognised long option by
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
        { "pattern", required_argument, nullptr, 0 },
        { "gpu-target", required_argument, nullptr, 0 },
        { "host-id", required_argument, nullptr, 0 },
        { "ucxx-host", required_argument, nullptr, 0 },
        { "ucxx-port", required_argument, nullptr, 0 },
        { "ucxx-tag", required_argument, nullptr, 0 },
        { "frame-bytes", required_argument, nullptr, 0 },
        { 0, 0, nullptr, 0 },
    };
    opterr = 0;
    while (true) {
        int idx = -1;
        const int c = getopt_long(argc, argv, "", opts, &idx);
        if (c == -1) {
            break;
        }
        if (c == '?' || idx < 0) {
            continue;
        }
        const std::string name(opts[idx].name);
        const std::string arg(optarg ? optarg : "");
        if (name == "role") {
            cfg.role = arg;
        } else if (name == "hololink") {
            cfg.hololink_ip = arg;
        } else if (name == "skip-reset") {
            cfg.skip_reset = true;
        } else if (name == "ibv-name") {
            cfg.ibv_name = arg;
        } else if (name == "critical-kernel") {
            cfg.kernel = arg;
        } else if (name == "bodies") {
            cfg.bodies = std::stoi(arg);
        } else if (name == "engine") {
            cfg.engine_path = arg;
        } else if (name == "ai-input-size") {
            cfg.ai_input_size = std::stoi(arg);
        } else if (name == "frame-limit") {
            cfg.frame_limit = std::stoll(arg);
        } else if (name == "metrics-file") {
            cfg.metrics_file = arg;
        } else if (name == "show-camera") {
            cfg.show_camera = true;
        } else if (name == "show-depth") {
            cfg.show_depth = true;
        } else if (name == "metrics-dir") {
            cfg.metrics_dir = arg;
        } else if (name == "ai-metrics-file") {
            cfg.ai_metrics_file = arg;
        } else if (name == "source") {
            cfg.source = arg;
        } else if (name == "expander-configuration") {
            cfg.expander_configuration = std::stoi(arg);
        } else if (name == "bayer-format") {
            cfg.bayer_format = std::stoi(arg);
        } else if (name == "csi-pixel-format") {
            cfg.pixel_format = std::stoi(arg);
        } else if (name == "camera-mode") {
            cfg.camera_mode_index = std::stoi(arg);
        } else if (name == "video-device") {
            cfg.video_device = arg;
        } else if (name == "video-width") {
            cfg.video_width = std::stoi(arg);
        } else if (name == "video-height") {
            cfg.video_height = std::stoi(arg);
        } else if (name == "video-format") {
            cfg.video_format = arg;
        } else if (name == "video-fps") {
            cfg.video_fps = std::stof(arg);
        } else if (name == "sim-transport") {
            cfg.sim_transport = arg;
        } else if (name == "sim-width") {
            cfg.sim_width = std::stoi(arg);
        } else if (name == "sim-height") {
            cfg.sim_height = std::stoi(arg);
        } else if (name == "sim-bytes") {
            cfg.sim_bytes = std::stoll(arg);
        } else if (name == "sim-fps") {
            cfg.sim_fps = std::stod(arg);
        } else if (name == "sim-port") {
            cfg.sim_port = std::stoi(arg);
        } else if (name == "sim-chunk") {
            cfg.sim_chunk = std::stoll(arg);
        } else if (name == "exposure") {
            cfg.exposure = std::stoi(arg);
        } else if (name == "analog-gain") {
            cfg.analog_gain = std::stoi(arg);
        } else if (name == "digital-gain") {
            cfg.digital_gain = std::stoi(arg);
        } else if (name == "knobs") {
            cfg.knobs = arg;
        } else if (name == "critical-core") {
            cfg.knob_cfg.critical_core = std::stoi(arg);
        } else if (name == "load-core") {
            cfg.knob_cfg.load_core = std::stoi(arg);
        } else if (name == "dispatcher-core") {
            cfg.knob_cfg.dispatcher_core = std::stoi(arg);
        } else if (name == "critical-sms") {
            cfg.knob_cfg.critical_sms = std::stoi(arg);
        } else if (name == "load-sms") {
            cfg.knob_cfg.load_sms = std::stoi(arg);
        } else if (name == "host-id") {
            cfg.host_id = std::stoll(arg);
        } else if (name == "ucxx-host") {
            cfg.ucxx_host = arg;
        } else if (name == "ucxx-port") {
            cfg.ucxx_port = std::stoi(arg);
        } else if (name == "ucxx-tag") {
            cfg.ucxx_tag = std::stoull(arg);
        } else if (name == "frame-bytes") {
            cfg.frame_bytes = std::stoi(arg);
        }
    }

    // Only the critical role produces measurements; the ai role is a pure antagonist.
    if (cfg.role == "critical" && !cfg.metrics_dir.empty() && cfg.metrics_file.empty()) {
        determinism_lab::RunDescription run;
        run.host_id = cfg.host_id;
        // source/gpu_target were hardcoded to roce/dgpu here with the note "this build is HSB +
        // dGPU only". That stopped being true once this app ran on the Mini (no RDMA NIC ->
        // LinuxReceiverOp, no discrete GPU) and the Spark (--source v4l2 -> USB webcam, GB10
        // iGPU), and the dashboard drew the wrong front-end box and row titles for both.
        run.source = (cfg.source == "v4l2") ? determinism_lab::kSourceUsb
            : (cfg.source == "sim")         ? determinism_lab::kSourceSim
                                            : determinism_lab::hsb_source_code();
        run.gpu_target = determinism_lab::gpu_target_code();
        // These four are reported exactly as they were before this shared the writer with
        // critical_path. knobs=0 is questionable -- the knobs ARE applied a few lines below
        // -- and load=true is a statement about the topology (the AI role is a separate process
        // that run_app.sh starts) rather than about a flag on this command line. Both are left
        // alone deliberately: changing what a run REPORTS moves numbers on the dashboard, and
        // that belongs in its own commit rather than riding along inside a refactor.
        run.knobs = 0;
        run.load = true;
        run.show_camera = false;
        run.show_depth = false;
        run.distributed = true;
        run.camera_mode = cfg.camera_mode_for_sidecar;
        run.frame_limit = cfg.frame_limit;
        run.kernel = cfg.kernel;
        run.bodies = cfg.bodies;
        run.ai_input_size = cfg.ai_input_size;
        cfg.metrics_file = determinism_lab::write_run_sidecar(cfg.metrics_dir, run);
    }

    // Translate the comma list into the KnobConfig the shared layer expects, and gate K1 on an
    // actual PREEMPT_RT kernel so it degrades to plain pinning elsewhere rather than failing.
    {
        const std::string& k = cfg.knobs;
        cfg.knob_cfg.k1_rt = k.find("k1") != std::string::npos;
        cfg.knob_cfg.k2_threads = k.find("k2") != std::string::npos;
        cfg.knob_cfg.k3_greenctx = k.find("k3") != std::string::npos;
        struct utsname un {};
        cfg.knob_cfg.have_rt_kernel = (uname(&un) == 0)
            && (std::string(un.version).find("PREEMPT_RT") != std::string::npos);
        if (cfg.role == "critical" && !cfg.knobs.empty()) {
            std::cout << "knobs: " << cfg.knobs
                      << (cfg.knob_cfg.have_rt_kernel ? "" : " (no PREEMPT_RT kernel)")
                      << std::endl;
        }
    }
    if (cfg.role == "critical") {
        determinism_lab::apply_dispatcher_env(cfg.knob_cfg);
        determinism_lab::apply_pm_qos(cfg.knob_cfg);
    }

    if (cfg.role == "ai") {
        // Same exposure as the single-process build: TensorRT engines are GPU-architecture
        // specific, and when the file is missing InferenceOp fails parameter validation and takes
        // the process down. Here that is less destructive (the critical role is a SEPARATE
        // process and keeps measuring) but it still produces a silent, confusing dead role, so
        // say plainly what is wrong and exit clean rather than dying inside graph activation.
        std::ifstream engine_probe(cfg.engine_path, std::ios::binary);
        if (!engine_probe.good()) {
            std::cerr << "\n*** AI role NOT STARTED: no TensorRT engine at " << cfg.engine_path
                      << "\n*** Engines are GPU-architecture specific and must be built on (or "
                         "for) this machine."
                      << "\n*** The critical role is unaffected and keeps measuring.\n"
                      << std::endl;
            return EXIT_SUCCESS;
        }
        auto app = holoscan::make_application<AiApp>(cfg);
        determinism_lab::configure_scheduler(*app);
        app->run();
    } else if (cfg.role == "camviz") {
        auto app = holoscan::make_application<CamVizApp>(cfg);
        determinism_lab::configure_scheduler(*app);
        app->run();
    } else if (cfg.role == "depthviz") {
        auto app = holoscan::make_application<DepthVizApp>(cfg);
        determinism_lab::configure_scheduler(*app);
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
        capture_cfg.transport = (cfg.source == "roce")     ? "auto"
            : (cfg.source == "linux")                      ? "sockets"
                                                           : cfg.source;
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

        const bool needs_bridge
            = (capture_cfg.transport != "v4l2") && (capture_cfg.transport != "sim");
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
            bridge_opts.exposure = cfg.exposure;
            bridge_opts.analog_gain = cfg.analog_gain;
            bridge_opts.digital_gain = cfg.digital_gain;
            bridge = determinism_lab::bring_up_bridge(bridge_opts);

            capture_cfg.cuda_context = bridge->cuda_context();
            capture_cfg.cuda_device_ordinal = bridge->cuda_device_ordinal();
            capture_cfg.channel = bridge->channel();
            capture_cfg.camera = bridge->camera();
        }
#endif

        auto app = holoscan::make_application<CriticalApp>(cfg, capture_cfg);
        app->enable_metadata(true);
        // The measured role, so this matters most: without it this build ran the default greedy
        // scheduler while critical_path ran the busy-poll EventBasedScheduler, and the two
        // topologies' numbers were being compared as though the apparatus were identical.
        determinism_lab::configure_scheduler(*app);
        app->run();
    } else {
        std::cerr << "unknown --role '" << cfg.role
                  << "' (expected: critical | ai | camviz | depthviz)" << std::endl;
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
