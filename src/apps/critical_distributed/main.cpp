/*
 * critical_distributed: the V2 architecture of the Determinism Lab demo.
 *
 * Same measurement as critical_under_load, but the pipeline is split into SEPARATE FRAGMENTS
 * which Holoscan runs as separate PROCESSES, connected over UCX.
 *
 * !! WRONG MECHANISM -- to be rewritten. This uses Holoscan's built-in DISTRIBUTED FRAGMENTS
 * (make_fragment + cross-fragment add_flow + --driver/--worker). The intended design is the
 * holohub UCXX operators (UcxxSenderOp / UcxxReceiverOp / UcxxEndpoint), where each side is an
 * ORDINARY Holoscan app and UCXX carries the data. See env/distributed_ucx_findings.md.
 *
 * !! MEASURED 2026-07-26: THIS FRAGMENT-BASED DESIGN IS NOT VIABLE. See OPEN QUESTION 2 below.
 * Note the failure is specific to the AppDriver path and does NOT imply UCXX will be slow: the
 * root cause below is an AppDriver method, and the UCXX operators never construct an AppDriver.
 * The critical path degrades from p50 1.05 ms (single-app) to p50 90.6 ms here -- ~86x worse --
 * because Holoscan DISABLES CUDA IPC on any iGPU-bearing platform (IGX Thor qualifies, even
 * though both fragments run on the dGPU), so each 16.6 MB 4K Bayer frame is copied
 * device->host->device on the critical fragment's own scheduler.
 *
 *   fragment "critical" : RoceReceiver -> CsiToBayer -> <critical kernel> -> Instrumentation
 *          |                                   \___ (UCX) ___
 *   fragment "ai"       :                                     -> preprocess -> DepthAnything -> sink
 *
 * WHY THIS IS A DETERMINISM KNOB, not just packaging: in the single-app build both branches
 * share one process and one CUDA context, so the antagonist's launches and the critical path's
 * launches queue through the same context. Splitting them gives the AI workload its own process
 * and its own context, which is a stronger isolation boundary than green contexts or thread
 * pinning can express. The single-app vs distributed comparison is the measurement we want.
 *
 * The critical branch stays entirely inside one fragment on purpose: t1 (arrival) and t2 (result
 * ready) are stamped in the same process, so the measurement is identical to the single-app
 * build and the two are directly comparable. Only the fan-out to the AI branch crosses UCX.
 *
 * Launch (single machine, three processes):
 *   critical_distributed --driver --worker --fragments all
 * or explicitly per process:
 *   critical_distributed --driver --worker --fragments critical
 *   critical_distributed --worker --fragments ai
 *
 * STATUS: scaffold. Builds and wires the fragments; see OPEN QUESTIONS at the bottom before
 * trusting any numbers from it.
 */

#include <getopt.h>

#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <thread>
#include <memory>
#include <string>

#include <hololink/common/cuda_helper.hpp>
#include <hololink/core/data_channel.hpp>
#include <hololink/core/enumerator.hpp>
#include <hololink/core/hololink.hpp>
#include <hololink/operators/csi_to_bayer/csi_to_bayer.hpp>
#include <hololink/operators/image_processor/image_processor.hpp>
#include <hololink/operators/roce_receiver/roce_receiver_op.hpp>
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>

#include <holoscan/holoscan.hpp>
#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/inference/inference.hpp>

#include "common/metrics_wire.hpp"
#include "operators/gpu_load/null_sink.hpp"
#include "operators/instrumentation/instrumentation.hpp"
#include "operators/nbody/nbody.hpp"
#include "operators/roi_reduce/roi_reduce.hpp"

namespace {

// FPGA_PTP_SYNC_STAT only reports that sync messages are seen; the FPGA servo keeps converging
// for tens of seconds after a reset. Poll offset-from-master so t0 and the machine clock really
// share a time domain before we measure. (Same logic as the single-app build; duplicated rather
// than shared because the two apps have no common header yet -- worth factoring out.)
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

struct Config {
    std::string hololink_ip = "192.168.0.3";
    bool skip_reset = false; // warm restart: FPGA still powered and PTP still locked
    std::string ibv_name = "roceP4p3s0f1";
    uint32_t ibv_port = 1;
    int32_t expander_configuration = 1;
    int64_t frame_limit = 0;
    int camera_mode_index = 0;
    std::string kernel = "roi"; // off | roi | nbody
    int32_t bodies = 65536;
    std::string engine_path = "/work/models/da3_DA3-BASE_dgpu.engine";
    int32_t ai_input_size = 714;   // one dynamic DA3 engine covers 294..1400
    std::string metrics_file;
    int64_t host_id = 1;
};

// ---------------------------------------------------------------------------------------------
// Fragment 1: the measured path. Owns the camera and the whole t1->t2 span, so the number it
// produces is directly comparable with the single-app build.
// ---------------------------------------------------------------------------------------------
class CriticalFragment : public holoscan::Fragment {
public:
    explicit CriticalFragment(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        using namespace holoscan;

        // Each fragment is its own process, so this fragment does its own CUDA + HSB bring-up
        // rather than inheriting it from main(). That is what makes the split real: the AI
        // fragment never touches this context.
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

        // Camera + PTP bring-up lives HERE rather than in main(), because in a distributed app
        // main() runs in every process (driver and both workers) while this fragment is only
        // constructed on the worker that actually owns the camera.
        auto hololink = hololink_channel_->hololink();
        hololink->start();
        if (!cfg_.skip_reset) {
            hololink->reset(); // resets the FPGA, which DROPS the PTP lock
            std::cout << "Waiting for PTP sync." << std::endl;
            if (!hololink->ptp_synchronize()) {
                throw std::runtime_error(
                    "Failed to synchronize PTP; is ptp4l running on this machine?");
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

        auto csi_pool = make_resource<BlockMemoryPool>("csi_pool", 1,
            camera_->get_width() * sizeof(uint16_t) * camera_->get_height(), 4);
        auto csi_to_bayer = make_operator<hololink::operators::CsiToBayerOp>("csi_to_bayer",
            Arg("allocator", csi_pool), Arg("cuda_device_ordinal", 0));
        camera_->configure_converter(csi_to_bayer);

        auto receiver = make_operator<hololink::operators::RoceReceiverOp>("receiver", condition,
            Arg("frame_size", csi_to_bayer->get_csi_length()), Arg("frame_context", cu_context_),
            Arg("ibv_name", cfg_.ibv_name), Arg("ibv_port", cfg_.ibv_port),
            Arg("hololink_channel", hololink_channel_.get()),
            Arg("device_start", std::function<void()>([this] { camera_->start(); })),
            Arg("device_stop", std::function<void()>([this] { camera_->stop(); })));

        std::shared_ptr<Operator> critical_op;
        if (cfg_.kernel == "nbody") {
            critical_op = make_operator<determinism_lab::NBodyOp>("nbody",
                Arg("bodies", cfg_.bodies), Arg("roi_width", 128), Arg("roi_height", 128));
        } else if (cfg_.kernel != "off") {
            critical_op = make_operator<determinism_lab::RoiReduceOp>(
                "roi_reduce", Arg("roi_width", 128), Arg("roi_height", 128));
        }

        auto instrumentation = make_operator<determinism_lab::InstrumentationOp>("instrumentation",
            Arg("record_capacity", int64_t { 4096 }), Arg("print_every", int64_t { 60 }),
            Arg("metrics_file", cfg_.metrics_file));

        add_flow(receiver, csi_to_bayer, { { "output", "input" } });
        if (critical_op) {
            add_flow(csi_to_bayer, critical_op, { { "output", "input" } });
            add_flow(critical_op, instrumentation, { { "output", "input" } });
        } else {
            add_flow(csi_to_bayer, instrumentation, { { "output", "input" } });
        }
        // csi_to_bayer's "output" is ALSO the cross-fragment source (wired in App::compose).
    }

private:
    const Config cfg_;
    CUcontext cu_context_ = nullptr;
    hololink::Metadata channel_metadata_;
    std::unique_ptr<hololink::DataChannel> hololink_channel_;
    std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera_;
};

// ---------------------------------------------------------------------------------------------
// Fragment 2: the antagonist, in its own process and its own CUDA context.
// ---------------------------------------------------------------------------------------------
class AiFragment : public holoscan::Fragment {
public:
    explicit AiFragment(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        using namespace holoscan;

        auto image_processor = make_operator<hololink::operators::ImageProcessorOp>(
            "image_processor", Arg("optical_black", 50), Arg("bayer_format", 3),
            Arg("pixel_format", 0));

        auto demosaic_pool = make_resource<BlockMemoryPool>("demosaic_pool", 1,
            3840UL * 4 * sizeof(uint16_t) * 2160UL, 3);
        auto demosaic = make_operator<ops::BayerDemosaicOp>("demosaic", Arg("pool", demosaic_pool),
            Arg("generate_alpha", true), Arg("alpha_value", 65535), Arg("bayer_grid_pos", 3),
            Arg("interpolation_mode", 0));

        auto fc1 = make_operator<ops::FormatConverterOp>("fc1",
            Arg("in_dtype", std::string("rgba16161616")), Arg("out_dtype", std::string("rgb888")),
            Arg("pool", make_resource<UnboundedAllocator>("fc1_pool")));
        auto fc2 = make_operator<ops::FormatConverterOp>("fc2",
            Arg("in_dtype", std::string("rgb888")), Arg("out_dtype", std::string("rgba8888")),
            Arg("pool", make_resource<UnboundedAllocator>("fc2_pool")));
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
            // Same two DA3 dynamic-shape requirements as the single-app build: holoinfer must be
            // told the input dims are dynamic, and CUDA Graphs must be OFF (capture does not
            // survive the dynamic-shape setup -- enqueueV3 dies with
            // cudaErrorStreamCaptureInvalidated).
            Arg("dynamic_input_dims", true), Arg("enable_cuda_graphs", false),
            Arg("allocator", make_resource<UnboundedAllocator>("inference_pool")));

        auto sink = make_operator<determinism_lab::NullSinkOp>("null_sink");

        // No metadata on this branch: it is a discard-output antagonist, and a second metadata
        // consumer races MetadataDictionary::update under the multithreaded scheduler.
        for (auto& op : { std::static_pointer_cast<Operator>(image_processor),
                 std::static_pointer_cast<Operator>(demosaic),
                 std::static_pointer_cast<Operator>(fc1),
                 std::static_pointer_cast<Operator>(fc2),
                 std::static_pointer_cast<Operator>(fc3),
                 std::static_pointer_cast<Operator>(inference),
                 std::static_pointer_cast<Operator>(sink) }) {
            op->enable_metadata(false);
        }

        add_flow(image_processor, demosaic, { { "output", "receiver" } });
        add_flow(demosaic, fc1, { { "transmitter", "source_video" } });
        add_flow(fc1, fc2, { { "tensor", "source_video" } });
        add_flow(fc2, fc3, { { "tensor", "source_video" } });
        add_flow(fc3, inference, { { "tensor", "receivers" } });
        add_flow(inference, sink, { { "transmitter", "input" } });
    }

private:
    const Config cfg_;
};

class DistributedApp : public holoscan::Application {
public:
    explicit DistributedApp(const Config& cfg)
        : cfg_(cfg)
    {
    }

    void compose() override
    {
        auto critical = make_fragment<CriticalFragment>("critical", cfg_);
        auto ai = make_fragment<AiFragment>("ai", cfg_);
        // The ONLY cross-process hop: the Bayer frame fanned out to the antagonist. UCX falls
        // back to CUDA IPC on one machine, so this is a device-buffer handover.
        add_flow(critical, ai, { { "csi_to_bayer.output", "image_processor.input" } });
    }

private:
    const Config cfg_;
};

} // namespace

int main(int argc, char** argv)
{
    Config cfg;
    const struct option opts[] = {
        { "hololink", required_argument, nullptr, 0 },
        { "skip-reset", no_argument, nullptr, 0 },
        { "ibv-name", required_argument, nullptr, 0 },
        { "critical-kernel", required_argument, nullptr, 0 },
        { "bodies", required_argument, nullptr, 0 },
        { "engine", required_argument, nullptr, 0 },
        { "ai-input-size", required_argument, nullptr, 0 },
        { "frame-limit", required_argument, nullptr, 0 },
        { "metrics-file", required_argument, nullptr, 0 },
        { "host-id", required_argument, nullptr, 0 },
        { 0, 0, nullptr, 0 },
    };
    // Holoscan's own distributed flags (--driver, --worker, --fragments, --address,
    // --worker-address, --config) are parsed by the framework, not by us. Silence getopt and skip
    // anything we do not recognise, otherwise it prints "unrecognized option '--address'" and
    // leaves idx stale -- which would then index opts[] out of the option we actually matched.
    opterr = 0;
    while (true) {
        int idx = -1;
        const int c = getopt_long(argc, argv, "", opts, &idx);
        if (c == -1) {
            break;
        }
        if (c == '?' || idx < 0) {
            continue; // a framework flag (or a genuinely unknown one); leave it for Holoscan
        }
        const std::string name(opts[idx].name);
        const std::string arg(optarg ? optarg : "");
        if (name == "hololink") {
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
        } else if (name == "host-id") {
            cfg.host_id = std::stoll(arg);
        }
    }

    auto app = holoscan::make_application<DistributedApp>(cfg);
    app->enable_metadata(true);
    app->run();
    return EXIT_SUCCESS;
}

/*
 * OPEN QUESTIONS — resolve before trusting numbers from this build:
 *
 * 2. ANSWERED 2026-07-26, and the answer is bad. The UCX fan-out perturbs the critical path
 *    catastrophically:
 *
 *        single-app   p50  1.05 ms   std 0.24   max   2.36    (612 frames)
 *        distributed  p50 90.56 ms   std 5.09   max 102.75    (13 frames)
 *
 *    All of it sits in `upstream` (t1 -> instrumentation entry), i.e. the host pipeline, with
 *    gpu_sync_wait still ~5 us -- so the GPU is idle and the critical fragment's SCHEDULER is the
 *    bottleneck. Frame rate collapses to ~1/6 fps and the scheduler logs thousands of
 *    "Deadlock detected after dispatch due to external event" warnings.
 *
 *    Root cause: the log line `Disabling CUDA IPC with UCX_TLS=^cuda_ipc`, from
 *    AppDriver::exclude_cuda_ipc_transport_on_igpu(). Holoscan turns CUDA IPC off for the WHOLE
 *    application whenever the platform has an integrated GPU. IGX Thor always does -- even when,
 *    as here, every fragment is pinned to the dGPU and the iGPU is not even visible to the
 *    container (NVIDIA_VISIBLE_DEVICES set to the dGPU UUID). Setting UCX_TLS=all in the
 *    environment does NOT override it; Holoscan rewrites the variable.
 *
 *    So this file's original claim -- "UCX falls back to CUDA IPC on a single machine, so device
 *    buffers are handed over rather than copied through the host" -- is FALSE on this platform.
 *    Every frame is a 3840*2160*2 = 16.6 MB round trip through host memory, ~1 GB/s at 60 fps,
 *    synchronously on the critical fragment's scheduler.
 *
 *    Ways forward, none yet tried:
 *      a. Shrink the cross-wire payload. Sending the AI branch's already-resized tensor
 *         (714*714*3 float = 6.1 MB, or 1.5 MB as uint8) instead of the full 4K Bayer frame is
 *         10-40x less data -- but it moves demosaic+resize INTO the critical fragment, which is
 *         exactly the GPU work we were trying to move out. Needs measuring both ways.
 *      b. Find a supported way to keep CUDA IPC on IGX Thor when no fragment uses the iGPU.
 *         Worth raising with the Holoscan team alongside the holoinfer NVBug -- the iGPU-based
 *         exclusion looks too broad for a dGPU-pinned application.
 *      c. Make the transmit non-blocking / drop-oldest so a slow AI fragment cannot stall the
 *         critical scheduler. Needed regardless (see 4), but does not fix the copy cost.
 *
 *      d. THE ACTUAL PLAN: drop fragments entirely and use the holohub UCXX operators. No
 *         AppDriver means exclude_cuda_ipc_transport_on_igpu() never runs, so (b) stops being a
 *         blocker; the sender is async with max_in_flight, which addresses (c); and each side is
 *         an ordinary app, so none of the three startup problems above exist.
 *
 *    The "Distributed Apps" dashboard button stays disabled until the UCXX rewrite is measured.
 *
 * 3. Bayer format / demosaic parameters in AiFragment are currently hard-coded (bayer_format 3,
 *    4K pool sizing). In the single-app build they come from the camera object, which this
 *    fragment deliberately does not have. Either pass them through the Config or send an already
 *    demosaiced frame across the wire.
 *
 * 4. Frame-drop semantics. If the AI fragment falls behind, what happens to the critical
 *    fragment? UCX backpressure could propagate into the critical path, which would defeat the
 *    purpose. Needs an explicit policy (drop-oldest on the transmit side).
 */
