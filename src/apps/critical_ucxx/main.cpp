/*
 * critical_ucxx: the V2 architecture of the Determinism Lab demo, done properly.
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
 * synchronously on the critical scheduler. See env/distributed_ucx_findings.md.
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
 *   critical_ucxx --role critical --ucxx-port 13337 [--metrics-dir ...]
 *   critical_ucxx --role ai       --ucxx-host 127.0.0.1 --ucxx-port 13337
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

// HSB/RoCE front-end. Absent where hololink has no RDMA receiver (the Mini) or no hololink at
// all (the Spark); those hosts build the V4L2 front-end only.
#ifdef HAVE_HOLOLINK
#include <hololink/common/cuda_helper.hpp>
#include <hololink/core/data_channel.hpp>
#include <hololink/core/enumerator.hpp>
#include <hololink/core/hololink.hpp>
#include <hololink/operators/csi_to_bayer/csi_to_bayer.hpp>
#include <hololink/operators/image_processor/image_processor.hpp>
#include <hololink/operators/linux_receiver/linux_receiver_op.hpp>
#ifdef HAVE_ROCE
#include <hololink/operators/roce_receiver/roce_receiver_op.hpp>
#endif
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>
#endif

#include <holoscan/holoscan.hpp>
#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/holoviz/holoviz.hpp>
#include <holoscan/operators/inference/inference.hpp>
#include <holoscan/operators/v4l2_video_capture/v4l2_video_capture.hpp>

#include "operators/ucxx_send_receive/receiver_op/ucxx_receiver_op.hpp"
#include "operators/ucxx_send_receive/sender_op/ucxx_sender_op.hpp"
#include "operators/ucxx_send_receive/ucxx_endpoint.hpp"

#include "common/metrics_wire.hpp"
#include "common/platform_probe.hpp"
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

// Same PTP convergence poll as the single-app build: FPGA_PTP_SYNC_STAT only reports that sync
// messages are seen, while the FPGA servo keeps converging for tens of seconds after a reset.
#ifdef HAVE_HOLOLINK
bool wait_for_ptp_convergence(const std::shared_ptr<hololink::Hololink>& hololink,
    int32_t threshold_ns = 10000, int required_consecutive = 6, double timeout_s = 180.0)
{
    const auto deadline
        = std::chrono::steady_clock::now() + std::chrono::duration<double>(timeout_s);
    int consecutive = 0;
    while (consecutive < required_consecutive) {
        const auto offset_ns
            = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));
        consecutive = (std::abs(offset_ns) < threshold_ns) ? consecutive + 1 : 0;
        if (std::chrono::steady_clock::now() > deadline) {
            std::cerr << "PTP offset-from-master did not converge below " << threshold_ns
                      << " ns within " << timeout_s << " s (last: " << offset_ns
                      << " ns); photon->memory numbers will be offset." << std::endl;
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(500));
    }
    return true;
}
#endif // HAVE_HOLOLINK

struct Config {
    std::string role = "critical"; // critical | ai | camviz | depthviz
    // Front-end. "roce" = HSB/IMX274 (T7000, Mini). "v4l2" = USB webcam (DGX Spark), which has
    // no HSB, no PTP and no Bayer stage -- so it has no photon->memory measurement either, and
    // its frame preparation is a format conversion rather than a demosaic.
    std::string source = "roce";
    std::string video_device = "/dev/video0";
    int32_t video_width = 1920;
    int32_t video_height = 1080;
    std::string video_format = "MJPG";
    float video_fps = 30.0F;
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
    // Same convention as critical_under_load so the dashboard can discover these runs: given a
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
    int wire_bytes() const
    {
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
    explicit CriticalApp(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        using namespace holoscan;

        if (cfg_.source == "v4l2") {
            compose_v4l2();
            return;
        }
#ifdef HAVE_HOLOLINK
        compose_hsb();
#else
        throw std::runtime_error(
            "critical_ucxx was built without the HSB/RoCE front-end; use --source v4l2");
#endif
    }

    // USB webcam front-end (DGX Spark). No HSB, no PTP, no CUDA driver context needed -- the
    // Holoscan ops use the CUDA runtime. There is no Bayer stage either, so "frame preparation"
    // here is the format conversion rather than unpack+demosaic; the span still exists and still
    // separates ingestion from the application kernel, which is what makes the two front-ends
    // comparable.
    void compose_v4l2()
    {
        using namespace holoscan;

        auto gc = determinism_lab::make_green_context_pools(*this, cfg_.knob_cfg);
        ArgList crit_stream;
        crit_stream.add(Arg("cuda_stream_pool",
            gc.active ? gc.critical
                      : make_resource<CudaStreamPool>("sp_critical", 0, 0, 0, 1, 24)));

        auto condition = cfg_.frame_limit
            ? std::static_pointer_cast<Condition>(
                  make_condition<CountCondition>("count", cfg_.frame_limit))
            : std::static_pointer_cast<Condition>(make_condition<BooleanCondition>("ok", true));

        auto source = make_operator<ops::V4L2VideoCaptureOp>("v4l2", condition,
            Arg("device", cfg_.video_device),
            Arg("width", static_cast<uint32_t>(cfg_.video_width)),
            Arg("height", static_cast<uint32_t>(cfg_.video_height)),
            Arg("frame_rate", cfg_.video_fps), Arg("pixel_format", cfg_.video_format),
            Arg("allocator", make_resource<UnboundedAllocator>("v4l2_pool")));
        auto stamp = make_operator<determinism_lab::ArrivalStampOp>("arrival_stamp");
        auto format_converter = make_operator<ops::FormatConverterOp>("v4l2_fc",
            Arg("in_dtype", std::string("rgba8888")), Arg("out_dtype", std::string("rgba8888")),
            Arg("out_tensor_name", std::string("frame")),
            Arg("pool", make_resource<UnboundedAllocator>("v4l2_fc_pool")), crit_stream);
        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp");

        std::shared_ptr<Operator> critical_op = make_kernel(crit_stream);

        auto instrumentation = make_operator<determinism_lab::InstrumentationOp>("instrumentation",
            Arg("record_capacity", int64_t { 4096 }), Arg("print_every", int64_t { 60 }),
            Arg("metrics_file", cfg_.metrics_file));

        auto endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint",
            Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port),
            Arg("listen", true));
        // tensor_name MUST match what the upstream operator named its output. UcxxSenderOp
        // resolves the buffer BY NAME (resolveEntityBuffer) and its default is "", which only
        // works for an unnamed tensor. The HSB path emits unnamed tensors so it never noticed;
        // FormatConverterOp here is configured with out_tensor_name="frame" because the
        // downstream kernels need a named TensorMap, so the sender found nothing and logged
        //     No sendable buffer found in input message
        // once per frame while dropping every one. The consumer then sat waiting forever.
        auto sender = make_operator<ops::UcxxSenderOp>("ucxx_sender", Arg("endpoint", endpoint),
            Arg("tag", cfg_.ucxx_tag), Arg("blocking", false),
            Arg("tensor_name", std::string("frame")),
            Arg("max_in_flight", uint64_t { 1 }));
        sender->enable_metadata(false);

        add_flow(source, stamp, { { "signal", "input" } });
        add_flow(stamp, format_converter, { { "output", "source_video" } });
        add_flow(format_converter, prep_stamp, { { "tensor", "input" } });
        if (critical_op) {
            add_flow(prep_stamp, critical_op, { { "output", "input" } });
            add_flow(critical_op, instrumentation, { { "output", "input" } });
        } else {
            add_flow(prep_stamp, instrumentation, { { "output", "input" } });
        }
        add_flow(format_converter, sender, { { "tensor", "in" } });

        // Second tee for the camera viewer, matching the HSB path. Without it --show-camera was
        // accepted on the webcam front-end but nothing ever listened on base+1, so camviz sat in
        // its connect retry forever. Same async/non-blocking contract as the AI tee, so a stalled
        // or absent viewer cannot push back on the critical path.
        if (cfg_.show_camera) {
            auto cam_endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint_cam",
                Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port + 1),
                Arg("listen", true));
            auto cam_sender = make_operator<ops::UcxxSenderOp>("ucxx_sender_cam",
                Arg("endpoint", cam_endpoint), Arg("tag", cfg_.ucxx_tag + 2),
                Arg("blocking", false), Arg("tensor_name", std::string("frame")),
                Arg("max_in_flight", uint64_t { 1 }));
            cam_sender->enable_metadata(false);
            add_flow(format_converter, cam_sender, { { "tensor", "in" } });
        }

        std::vector<std::shared_ptr<Operator>> critical_ops {
            std::static_pointer_cast<Operator>(source),
            std::static_pointer_cast<Operator>(stamp),
            std::static_pointer_cast<Operator>(format_converter),
            std::static_pointer_cast<Operator>(prep_stamp),
            std::static_pointer_cast<Operator>(instrumentation),
        };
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

#ifdef HAVE_HOLOLINK
    void compose_hsb()
    {
        using namespace holoscan;

        CudaCheck(cuInit(0));
        CUdevice cu_device;
        CudaCheck(cuDeviceGet(&cu_device, 0));
        CudaCheck(cuDevicePrimaryCtxRetain(&cu_context_, cu_device));

        channel_metadata_ = hololink::Enumerator::find_channel(cfg_.hololink_ip);
        hololink_channel_ = std::make_unique<hololink::DataChannel>(channel_metadata_);
        camera_ = std::make_shared<hololink::sensors::NativeImx274Sensor>(
            *hololink_channel_, cfg_.expander_configuration);
        const auto mode
            = static_cast<hololink::sensors::imx274_mode::Mode>(cfg_.camera_mode_index);
        camera_->set_mode(mode);

        auto hololink = hololink_channel_->hololink();
        hololink->start();
        if (!cfg_.skip_reset) {
            hololink->reset(); // resets the FPGA, which DROPS the PTP lock
            std::cout << "Waiting for PTP sync." << std::endl;
            if (!hololink->ptp_synchronize()) {
                // Same fallback as the single-process build: PTP_SYNC_STAT only reports that sync
                // messages were recently SEEN, and after a reset it can read 0 while the servo is
                // actually tracking. Observed here as a cold start refusing to launch with
                // PTP_SYNC_STAT=0x0 while FPGA_PTP_OFM read -8 ns. Trust the offset, which is the
                // thing the measurement depends on, rather than the status bit.
                const auto offset_ns
                    = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));
                if (std::abs(offset_ns) < 100000) {
                    std::cout << "PTP_SYNC_STAT is clear, but offset-from-master is " << offset_ns
                              << " ns -- the clock is tracking; continuing." << std::endl;
                } else {
                    throw std::runtime_error("Failed to synchronize PTP (offset-from-master "
                        + std::to_string(offset_ns) + " ns); is ptp4l running on this machine?");
                }
            }
            std::cout << "PTP sync messages seen; waiting for offset convergence." << std::endl;
            wait_for_ptp_convergence(hololink);
            std::cout << "PTP converged." << std::endl;
        } else {
            std::cout << "Skipping reset (warm restart); assuming PTP already converged."
                      << std::endl;
        }
        camera_->setup_clock();
        camera_->configure(mode);
        camera_->set_digital_gain_reg(4);

        auto condition = cfg_.frame_limit
            ? std::static_pointer_cast<Condition>(
                  make_condition<CountCondition>("count", cfg_.frame_limit))
            : std::static_pointer_cast<Condition>(make_condition<BooleanCondition>("ok", true));

        // K3 (green context) if requested, otherwise an explicit stream pool -- GXF's internal
        // default caps at 5 streams and the prep chain pushes the critical branch past that, at
        // which point allocation fails silently every frame.
        auto gc = determinism_lab::make_green_context_pools(*this, cfg_.knob_cfg);
        ArgList crit_stream;
        if (gc.active) {
            crit_stream.add(Arg("cuda_stream_pool", gc.critical));
        } else {
            crit_stream.add(Arg("cuda_stream_pool",
                make_resource<CudaStreamPool>("sp_critical", 0, 0, 0, 1, 24)));
        }

        // 8, not 4, and for the same reason every other pool here is 8: block count has to cover
        // the pipeline's in-flight depth, which is set by the SLOWEST consumer rather than by this
        // operator. This one was missed when the others were raised, and it starved as soon as the
        // depth viewer started doing real work -- "failed to create out_message", which aborts the
        // role outright instead of degrading.
        auto csi_pool = make_resource<BlockMemoryPool>("csi_pool", 1,
            camera_->get_width() * sizeof(uint16_t) * camera_->get_height(), 8);
        auto csi_to_bayer = make_operator<hololink::operators::CsiToBayerOp>("csi_to_bayer",
            Arg("allocator", csi_pool), Arg("cuda_device_ordinal", 0));
        camera_->configure_converter(csi_to_bayer);

        // Receiver choice is a HARDWARE fact, not a preference: RoceReceiverOp needs an RDMA
        // NIC, which the Mini does not have. LinuxReceiverOp takes the same HSB stream over
        // ordinary sockets and derives from the same BaseReceiverOp, so everything downstream --
        // including the t1 stamp and the frame metadata the instrumentation reads -- is identical.
        const ArgList receiver_common {
            Arg("frame_size", csi_to_bayer->get_csi_length()), Arg("frame_context", cu_context_),
            Arg("hololink_channel", hololink_channel_.get()),
            Arg("device_start", std::function<void()>([this] { camera_->start(); })),
            Arg("device_stop", std::function<void()>([this] { camera_->stop(); })),
        };
        std::shared_ptr<Operator> receiver;
#ifdef HAVE_ROCE
        if (cfg_.source != "linux") {
            receiver = make_operator<hololink::operators::RoceReceiverOp>("receiver", condition,
                receiver_common, Arg("ibv_name", cfg_.ibv_name), Arg("ibv_port", cfg_.ibv_port));
        }
#endif
        if (!receiver) {
            receiver = make_operator<hololink::operators::LinuxReceiverOp>(
                "receiver", condition, receiver_common);
            std::cout << "receiver: LinuxReceiverOp (sockets)" << std::endl;
        }

        std::shared_ptr<Operator> critical_op;
        if (cfg_.kernel == "nbody") {
            critical_op = make_operator<determinism_lab::NBodyOp>("nbody",
                Arg("bodies", cfg_.bodies), Arg("roi_width", 128), Arg("roi_height", 128),
                crit_stream);
        } else if (cfg_.kernel != "off") {
            critical_op = make_operator<determinism_lab::RoiReduceOp>("roi_reduce",
                Arg("roi_width", 128), Arg("roi_height", 128), crit_stream);
        }

        auto instrumentation = make_operator<determinism_lab::InstrumentationOp>("instrumentation",
            Arg("record_capacity", int64_t { 4096 }), Arg("print_every", int64_t { 60 }),
            Arg("metrics_file", cfg_.metrics_file));

        // The UCXX tee. listen=true: this side is the server, so it can be up and measuring
        // before the AI app exists. blocking=false so a missing or slow AI app causes DROPS
        // rather than backpressure into the critical path -- the single most important setting
        // in this file.
        auto endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint",
            Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port),
            Arg("listen", true));
        auto sender = make_operator<ops::UcxxSenderOp>("ucxx_sender", Arg("endpoint", endpoint),
            Arg("tag", cfg_.ucxx_tag), Arg("blocking", false), Arg("max_in_flight", uint64_t { 1 }));
        // The tee carries no metadata: a second metadata consumer off the stamp races
        // MetadataDictionary::update under the multithreaded scheduler (same reason the
        // single-app build disables metadata on its whole load branch).
        sender->enable_metadata(false);

        // Frame preparation, measured as its own span -- same chain and same reasoning as the
        // single-process build, so the two topologies stay directly comparable. Without this the
        // distributed build would report an empty Frame Preparation row and a Critical Compute
        // figure that silently included ingestion, i.e. the exact mislabelling we just removed.
        const auto prep_bayer_format = camera_->get_bayer_format();
        auto prep_image_processor = make_operator<hololink::operators::ImageProcessorOp>(
            "prep_image_processor", Arg("optical_black", 50),
            Arg("bayer_format", static_cast<int>(prep_bayer_format)),
            Arg("pixel_format", static_cast<int>(camera_->get_pixel_format())));
        // 8 blocks, not 3: the block count has to cover the pipeline's in-flight depth, and that
        // depth is set by how slow the CRITICAL KERNEL is. Three was sized against the 0.5 ms
        // ROI kernel; N-Body at 128k takes ~10 ms per frame, so buffers pile up and the pool
        // runs dry with "Too many chunks allocated, memory of size 66355200 not available" --
        // every frame, which looked like N-Body simply refusing to start.
        auto prep_demosaic_pool = make_resource<BlockMemoryPool>("prep_demosaic_pool", 1,
            static_cast<uint64_t>(camera_->get_width()) * 4 * sizeof(uint16_t)
                * camera_->get_height(),
            8);
        auto prep_demosaic = make_operator<ops::BayerDemosaicOp>("prep_demosaic",
            Arg("pool", prep_demosaic_pool), Arg("generate_alpha", true),
            Arg("alpha_value", 65535),
            Arg("bayer_grid_pos", static_cast<int>(prep_bayer_format)),
            Arg("interpolation_mode", 0), crit_stream);
        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp");

        add_flow(receiver, csi_to_bayer, { { "output", "input" } });
        add_flow(csi_to_bayer, prep_image_processor, { { "output", "input" } });
        add_flow(prep_image_processor, prep_demosaic, { { "output", "receiver" } });
        add_flow(prep_demosaic, prep_stamp, { { "transmitter", "input" } });
        if (critical_op) {
            add_flow(prep_stamp, critical_op, { { "output", "input" } });
            add_flow(critical_op, instrumentation, { { "output", "input" } });
        } else {
            add_flow(prep_stamp, instrumentation, { { "output", "input" } });
        }
        // Tee AFTER the correction, not from csi_to_bayer. ImageProcessorOp works IN PLACE on
        // the buffer it is handed, so a sender reading csi_to_bayer's output was serialising a
        // frame that prep_image_processor was concurrently rewriting -- a race that corrupted
        // whatever the consumer roles received. Sending the corrected frame also means the
        // consumers no longer repeat the correction, which was a second in-place pass.
        add_flow(prep_image_processor, sender, { { "output", "in" } });

        // K1/K2. Note the load-branch vector is EMPTY here by construction: in this topology the
        // AI workload is a different process entirely, so there is no load branch to pin off the
        // critical core -- the process split has already done that job more thoroughly than K2
        // can. K2 still gives the critical branch its own pinned worker.
        std::vector<std::shared_ptr<Operator>> critical_ops {
            std::static_pointer_cast<Operator>(receiver),
            std::static_pointer_cast<Operator>(csi_to_bayer),
            std::static_pointer_cast<Operator>(prep_image_processor),
            std::static_pointer_cast<Operator>(prep_demosaic),
            std::static_pointer_cast<Operator>(prep_stamp),
            std::static_pointer_cast<Operator>(instrumentation),
        };
        if (critical_op) {
            critical_ops.push_back(critical_op);
        }
        determinism_lab::apply_thread_pinning(*this, cfg_.knob_cfg, critical_ops, {});

        // Second tee, only if the camera viewer was asked for. Same async/non-blocking contract
        // as the AI tee, so a stalled or absent viewer cannot push back on the critical path.
        if (cfg_.show_camera) {
            auto cam_endpoint = make_resource<ops::UcxxEndpoint>("ucxx_endpoint_cam",
                Arg("hostname", std::string("0.0.0.0")), Arg("port", cfg_.ucxx_port + 1),
                Arg("listen", true));
            auto cam_sender = make_operator<ops::UcxxSenderOp>("ucxx_sender_cam",
                Arg("endpoint", cam_endpoint), Arg("tag", cfg_.ucxx_tag + 2),
                Arg("blocking", false), Arg("max_in_flight", uint64_t { 1 }));
            cam_sender->enable_metadata(false);
            add_flow(prep_image_processor, cam_sender, { { "output", "in" } });
        }
    }

#endif // HAVE_HOLOLINK

private:
    const Config cfg_;
#ifdef HAVE_HOLOLINK
    CUcontext cu_context_ = nullptr;
    hololink::Metadata channel_metadata_;
    std::unique_ptr<hololink::DataChannel> hololink_channel_;
    std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera_;
#endif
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

        // The webcam already delivers RGBA8888, so the Bayer stages do not exist on that path
        // and one FormatConverter reaches the engine input. Branching here rather than in a
        // second app means both front-ends share the UCXX/inference/benchmark tail exactly,
        // which is what makes their numbers comparable.
        const bool usb = (cfg_.source == "v4l2");

        // No ImageProcessorOp here: the critical role now corrects ONCE and sends the corrected
        // frame, so repeating it would apply optical-black subtraction and white balance twice.
        std::shared_ptr<Operator> demosaic, fc1, fc2;

        if (!usb) {
            // 8 blocks for the same reason as the critical path's pool: a slow consumer makes
            // frames pile up, and an exhausted BlockMemoryPool fails every frame without aborting.
            auto demosaic_pool = make_resource<BlockMemoryPool>("demosaic_pool", 1,
                3840UL * 4 * sizeof(uint16_t) * 2160UL, 8);
            demosaic = make_operator<ops::BayerDemosaicOp>("demosaic", Arg("pool", demosaic_pool),
                Arg("generate_alpha", true), Arg("alpha_value", 65535),
                Arg("bayer_grid_pos", cfg_.bayer_format),
                Arg("interpolation_mode", 0), ai_stream);
            fc1 = make_operator<ops::FormatConverterOp>("fc1",
                Arg("in_dtype", std::string("rgba16161616")),
                Arg("out_dtype", std::string("rgb888")),
                Arg("pool", make_resource<UnboundedAllocator>("fc1_pool")));
            fc2 = make_operator<ops::FormatConverterOp>("fc2",
                Arg("in_dtype", std::string("rgb888")), Arg("out_dtype", std::string("rgba8888")),
                Arg("pool", make_resource<UnboundedAllocator>("fc2_pool")));
        }
        auto fc3 = make_operator<ops::FormatConverterOp>("fc3",
            Arg("in_dtype", std::string("rgba8888")),
            Arg("out_tensor_name", std::string("preprocessed")),
            Arg("out_dtype", std::string("float32")), Arg("resize_width", cfg_.ai_input_size),
            Arg("resize_height", cfg_.ai_input_size), Arg("scale_min", 0.0F),
            Arg("scale_max", 1.0F), Arg("out_channel_order", std::vector<int> { 0, 1, 2 }),
            Arg("pool", make_resource<UnboundedAllocator>("fc3_pool")));

        ops::InferenceOp::DataMap model_path_map;
        model_path_map.insert("depth", cfg_.engine_path);
        ops::InferenceOp::DataVecMap pre_processor_map;
        pre_processor_map.insert("depth", { "preprocessed" });
        ops::InferenceOp::DataVecMap inference_map;
        inference_map.insert("depth", { "inference_output" });
        auto inference = make_operator<ops::InferenceOp>("da_inference",
            Arg("backend", std::string("trt")), Arg("model_path_map", model_path_map),
            Arg("pre_processor_map", pre_processor_map), Arg("inference_map", inference_map),
            Arg("is_engine_path", true), Arg("input_on_cuda", true), Arg("output_on_cuda", true),
            Arg("enable_fp16", true),
            // DA3 is a dynamic-shape engine: holoinfer must be told so, and CUDA Graphs must be
            // OFF because capture does not survive the dynamic-shape setup (enqueueV3 dies with
            // cudaErrorStreamCaptureInvalidated).
            Arg("dynamic_input_dims", true), Arg("enable_cuda_graphs", false),
            Arg("allocator", make_resource<UnboundedAllocator>("inference_pool")), ai_stream);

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

        for (auto& op : { std::static_pointer_cast<Operator>(ai_stamp),
                 std::static_pointer_cast<Operator>(ai_bench),
                 std::static_pointer_cast<Operator>(ucxx_receiver),
                 demosaic, fc1, fc2,
                 std::static_pointer_cast<Operator>(fc3),
                 std::static_pointer_cast<Operator>(inference) }) {
            if (op) {
                op->enable_metadata(false);
            }
        }
        if (depth_sender) {
            depth_sender->enable_metadata(false);
        }

        add_flow(ucxx_receiver, ai_stamp, { { "out", "input" } });
        if (usb) {
            add_flow(ai_stamp, fc3, { { "output", "source_video" } });
        } else {
            add_flow(ai_stamp, demosaic, { { "output", "receiver" } });
            add_flow(demosaic, fc1, { { "transmitter", "source_video" } });
            add_flow(fc1, fc2, { { "tensor", "source_video" } });
            add_flow(fc2, fc3, { { "tensor", "source_video" } });
        }
        add_flow(fc3, inference, { { "tensor", "receivers" } });
        add_flow(inference, ai_bench, { { "transmitter", "input" } });
        if (depth_sender) {
            add_flow(inference, depth_sender, { { "transmitter", "in" } });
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
        if (cfg_.source == "v4l2") {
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
        const std::time_t now_t = std::time(nullptr);
        std::tm tm_buf {};
        localtime_r(&now_t, &tm_buf);
        char stamp[32];
        std::strftime(stamp, sizeof(stamp), "%Y%m%d_%H%M%S", &tm_buf);
        const std::string run_id
            = std::string("run_") + stamp + "_host" + std::to_string(cfg.host_id);
        cfg.metrics_file = cfg.metrics_dir + "/" + run_id + ".bin";
        const std::string sidecar = cfg.metrics_dir + "/" + run_id + ".json";
        if (std::FILE* j = std::fopen(sidecar.c_str(), "w")) {
            // source/gpu_target were hardcoded to roce/dgpu here with the note "this build is HSB
            // + dGPU only". That stopped being true once this app ran on the Mini (no RDMA NIC ->
            // LinuxReceiverOp, no discrete GPU) and the Spark (--source v4l2 -> USB webcam, GB10
            // iGPU), and the dashboard drew the wrong front-end box and row titles for both.
            const int64_t sidecar_source = (cfg.source == "v4l2")
                ? determinism_lab::kSourceUsb
                : determinism_lab::hsb_source_code();
            const int64_t sidecar_gpu = determinism_lab::gpu_target_code();
            std::fprintf(j,
                "{\"run_id\":\"%s\",\"start_unix_s\":%lld,\"host_id\":%lld,\"source\":%lld,"
                "\"gpu_target\":%lld,\"knobs\":0,\"load\":true,\"show_camera\":false,"
                "\"show_depth\":false,\"camera_mode\":%d,\"frame_limit\":%lld,"
                "\"kernel\":\"%s\",\"bodies\":%d,\"ai_input_size\":%d,"
                "\"wire_version\":%d,\"distributed\":true}\n",
                run_id.c_str(), static_cast<long long>(now_t),
                static_cast<long long>(cfg.host_id),
                static_cast<long long>(sidecar_source), static_cast<long long>(sidecar_gpu),
                cfg.camera_mode_for_sidecar,
                static_cast<long long>(cfg.frame_limit), cfg.kernel.c_str(),
                static_cast<int>(cfg.bodies), static_cast<int>(cfg.ai_input_size), static_cast<int>(determinism_lab::kMetricsVersion));
            std::fclose(j);
        }
        std::cout << "metrics run: " << cfg.metrics_file << std::endl;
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
        auto app = holoscan::make_application<CriticalApp>(cfg);
        app->enable_metadata(true);
        // The measured role, so this matters most: without it this build ran the default greedy
        // scheduler while critical_under_load ran the busy-poll EventBasedScheduler, and the two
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
